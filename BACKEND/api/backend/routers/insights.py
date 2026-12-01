from fastapi import APIRouter, HTTPException, Depends, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from typing import List, Optional, Any, Union, AsyncGenerator, Dict
import json
import hashlib
import logging
import traceback
import asyncio
from datetime import datetime
import pandas as pd
import numpy as np
from config.database import get_db, db_manager
from core.dependencies import get_current_user
from models import User, Dashboard, DashboardWidget, Chart
from schemas import InsightContextResponse, InsightGenerationRequest, ChatInsightRequest
from services.cache import redis_manager
from services.llm_provider import get_llm_3_1_lite
from utils.permissions import calculate_effective_permission
from langchain_core.messages import SystemMessage, HumanMessage
router = APIRouter()
insights_logger = logging.getLogger("insights")

# AI Summarization 

# Hashing Utilities
def compute_data_hash(data: Any) -> str:
    """
    Creates a deterministic SHA-256 hash of the widget data.
    Crucial for the caching strategy: only regenerate insights if data changes.
    """
    if data is None:
        return "empty_data"
    
    try:
        serialized_data = json.dumps(data, sort_keys=True, default=str)
        return hashlib.sha256(serialized_data.encode("utf-8")).hexdigest()
    except Exception as e:
        print(f"Error computing data hash: {str(e)}")
        return "hash_error_fallback"

def log_insight_step(message: str, widget_id: Optional[int] = None, data: Any = None):
    # Logging removed to prevent blocking the async event loop
    pass

# Data Preparation Service
def extract_data_sample(chart_data_raw: Union[str, Dict, List], limit: int = 15) -> str:
    """
    Parses raw chart data and creates a dense statistical summary and a representative CSV sample,
    including advanced heuristics like growth, volatility, and anomalies.
    """
    try:
        data_obj = chart_data_raw
        if isinstance(chart_data_raw, str):
            try:
                data_obj = json.loads(chart_data_raw)
            except json.JSONDecodeError:
                return "Error: Could not decode JSON data"
        
        records = []

        if isinstance(data_obj, list):
            records = data_obj
        elif isinstance(data_obj, dict):
            if "data" in data_obj and isinstance(data_obj["data"], list):
                records = data_obj["data"]
            elif "rows" in data_obj and isinstance(data_obj["rows"], list):
                records = data_obj["rows"]
            else:
                records = [data_obj]
        
        if not records:
            return "Error: No records found"

        df = pd.DataFrame(records)
        if df.empty:
            return "Error: DataFrame is empty"

        # 1. Generate Statistical Summary
        summary_lines = ["**DATA SHAPE & TRENDS (Pre-calculated)**"]
        summary_lines.append(f"- Total Records: {len(df)}")
        
        numeric_cols = df.select_dtypes(include=[np.number]).columns
        categorical_cols = df.select_dtypes(include=['object', 'string', 'category']).columns
        
        # --- Advanced Heuristics ---
        
        def _fmt(col: str) -> str:
            return col.replace('_', ' ').title()

        # A. Basic Numeric Aggregations & Volatility & Zeros
        for col in numeric_cols:
            col_sum = df[col].sum()
            col_mean = df[col].mean()
            col_max = df[col].max()
            col_min = df[col].min()
            col_std = df[col].std()

            stats_str = f"- {_fmt(col)}: Sum={col_sum:g}, Avg={col_mean:g}, Min={col_min:g}, Max={col_max:g}"

            # Volatility (Coefficient of Variation) if applicable
            if pd.notna(col_std) and col_mean != 0:
                cv = (col_std / abs(col_mean)) * 100
                if cv > 100:
                    stats_str += f", Volatility=High ({cv:.0f}% CV)"
                elif cv < 15:
                    stats_str += f", Volatility=Low (Stable)"
            # Zero-value Analysis
            zero_count = (df[col] == 0).sum()
            if zero_count > 0:
                zero_pct = (zero_count / len(df)) * 100
                if zero_pct > 5:
                    stats_str += f", Zeros={zero_pct:.1f}% of rows"

            summary_lines.append(stats_str)

            # Trend / Period-over-Period (assuming implicit sort order if no explicit date)
            # Only calculate trend if there are enough rows (e.g., > 10)
            if len(df) > 10:
                half_idx = len(df) // 2
                first_half_sum = df[col].iloc[:half_idx].sum()
                second_half_sum = df[col].iloc[half_idx:].sum()
                if first_half_sum != 0:
                    growth = ((second_half_sum - first_half_sum) / abs(first_half_sum)) * 100
                    trend_dir = "+" if growth > 0 else ""
                    summary_lines.append(f"  * {_fmt(col)} Trend: {trend_dir}{growth:.1f}% from first half of data to second half")

        # B. Categorical Concentration (Pareto)
        for col in categorical_cols:
            # Skip high-cardinality columns like IDs or unique descriptions
            if df[col].nunique() > len(df) * 0.8 or df[col].nunique() > 50:
                 continue
            top_counts = df[col].value_counts(normalize=True).head(3)
            if not top_counts.empty:
                top_items = top_counts.index.tolist()
                top_share = top_counts.sum() * 100
                if top_share > 50: # If top 3 make up majority
                    summary_lines.append(f"- {_fmt(col)} Concentration: Top items ({', '.join(str(x) for x in top_items)}) account for {top_share:.1f}% of occurrences.")

        # 2. Extract Representative Sample
        sample_indices = set()
        
        # Add first and last few rows
        head_tail_limit = min(3, len(df))
        sample_indices.update(df.head(head_tail_limit).index)
        sample_indices.update(df.tail(head_tail_limit).index)

        # C. Anomaly Extraction ( > 2 Std Dev)
        for col in numeric_cols:
            sample_indices.add(df[col].idxmax())
            sample_indices.add(df[col].idxmin())
            
            col_mean = df[col].mean()
            col_std = df[col].std()
            if pd.notna(col_std) and col_std > 0:
                # Find rows strictly > 2 standard deviations away
                anomalies = df[abs(df[col] - col_mean) > (2 * col_std)]
                if not anomalies.empty:
                    # Take up to 2 distinct anomalies per column to avoid overcrowding
                    sample_indices.update(anomalies.head(2).index)
            
        # If we still have room, add some random rows from the middle
        remaining_slots = limit - len(sample_indices)
        if remaining_slots > 0 and len(df) > len(sample_indices):
            available_indices = list(set(df.index) - sample_indices)
            random_sample = df.loc[available_indices].sample(n=min(remaining_slots, len(available_indices)), random_state=42)
            sample_indices.update(random_sample.index)

        # Sort indices to maintain order and extract sample
        sorted_indices = sorted(list(sample_indices))
        sampled_df = df.loc[sorted_indices]

        # 3. Convert Sample to CSV
        csv_sample = sampled_df.to_csv(index=False)

        final_instruction = "\n".join(summary_lines) + "\n\n**KEY DATA POINTS (CSV Format)**\n" + csv_sample
        return final_instruction
    
    except Exception as e:
        print(f"Error distilling data sample: {str(e)}")
        # Fallback to simple JSON slicing if pandas fails
        try:
             return f"Fallback Sampling:\n{json.dumps(records[:10], default=str)}"
        except:
             return "Error: Could not extract data sample"


# Prompt for AI Summarization
SYSTEM_PROMPT = """
You are an Expert Business Intelligence Analyst.
Analyze the provided statistical profile and representative data sample to generate a concise, high-value summary.

**SCOPE**: You only handle BI-related data analysis. 

**STRICT OUTPUT RULES:**
1. **Format:** Use strict Markdown.
2. **Structure:** You MUST use these headers exactly:
   * `## Key Metrics`
   * `## Trends & Behaviors`
   * `## Anomalies & Observations`
3. **Constraints:**
   * **NO** introductions or filler text. Start immediately with the headers.
   * **MANDATORY:** You MUST output a **double newline** (`\\n\\n`) after every header.
   * **NO** concluding remarks.
   * Total response must be under 200 words.
   * Present all column/field names in Title Case with spaces (e.g. "Revenue 2023" not "revenue_2023"). Never use raw snake_case identifiers.
4. **Data Interpretation:**
   * You will receive pre-calculated statistics (Sum, Min, Max, Avg, Volatility, Growth) and a sample of the raw data in CSV format. 
   * Use the exact numbers and heuristics provided in the 'DATA SHAPE & TRENDS' section.
   * Do not guess trends from the CSV sample alone; rely heavily on the pre-calculated Trend and Concentration metrics.
"""

CHAT_SUMMARY_SYSTEM_PROMPT = """
You are a friendly analyst sharing quick insights in a conversational way.

STRICT RULES:
- Write exactly 3 short, natural sentences (like you're chatting with a colleague)
- Each sentence should be conversational and engaging, max 20 words
- Start each sentence directly with the insight — no phrases like "The data shows" or "Based on the analysis"
- Use real numbers from the data, phrased naturally (e.g., "Revenue hit $2.5M" not "Revenue: $2.5M")
- Cover: top result, a trend or comparison, one anomaly or notable finding
- Write in a warm, ChatGPT-like tone — friendly and clear
- NO bullet points, NO headers, NO markdown formatting, NO technical jargon
- Never mention tables, databases, SQL, or queries
"""


def construct_user_prompt(widget_title: str, chart_type: str, sql_query:str, data_sample: str) -> str:
    return f"""
    **WIDGET CONTEXT**
    Title: {widget_title}
    Type: {chart_type}
    
    **DATA SOURCE**
    SQL Query: `{sql_query}`
    
    {data_sample}
    
    **TASK**
    Generate structured insights following the system rules.
    """

def construct_chat_summary_prompt(title: str, chart_type: str, sql_query: str, data_sample: str) -> str:
    return f"""Chart: {title} ({chart_type})
Query: {sql_query}

{data_sample}

Give 3 bullet insights."""



async def generate_insight_stream(
    dashboard_id: int,
    widget_id: int,
    user: User,  # Changed from user_id: int to user: User object
    force_refresh: bool
) -> AsyncGenerator[str, None]:
    """
    Fetch -> Hash -> Redis Check -> LLM Stream -> Redis Save
    """
    
    async with db_manager.SessionLocal() as db:
        # 1. Validation & Data Fetching
        stmt = (
            select(DashboardWidget)
            .join(Dashboard, DashboardWidget.dashboard_id == Dashboard.id)
            .options(
                selectinload(DashboardWidget.chart),
                selectinload(DashboardWidget.dashboard)
            )
            .where(
                DashboardWidget.id == widget_id,
                Dashboard.id == dashboard_id
                # REMOVED strict user_id check: Dashboard.user_id == user.id
            )
        )
        result = await db.execute(stmt)
        widget = result.scalar_one_or_none()

        if not widget or not widget.dashboard:
            yield f"data: {json.dumps({'type': 'error', 'data': 'Widget or Dashboard not found.'})}\n\n"
            return
            
        # RBAC Check
        permission = await calculate_effective_permission(user, widget.dashboard, db)
        if not permission:
            yield f"data: {json.dumps({'type': 'error', 'data': 'Access denied.'})}\n\n"
            return
            
        if not widget.chart:
            yield f"data: {json.dumps({'type': 'error', 'data': 'Widget is not linked to a chart.'})}\n\n"
            return

        # 2. Cache Resolution (Hash computation)
        raw_data = widget.chart.chart_data
        if not raw_data:
            yield f"data: {json.dumps({'type': 'error', 'data': 'No data available to analyze.'})}\n\n"
            return

        try:
            data_json = json.loads(raw_data) if isinstance(raw_data, str) else raw_data
        except json.JSONDecodeError:
            yield f"data: {json.dumps({'type': 'error', 'data': 'Invalid Data Format.'})}\n\n"
            return

        data_hash = compute_data_hash(data_json)
        cache_key = f"insights:{widget_id}:{data_hash}"

        # 3. Redis Check (Hit)
        if not force_refresh and redis_manager.redis_client:
            try:
                cached_insight = await asyncio.wait_for(redis_manager.redis_client.get(cache_key), timeout=2.0)
                if cached_insight:
                    # Immediate Streaming of cached content using JSON format
                    response_text = cached_insight.decode('utf-8') if isinstance(cached_insight, bytes) else str(cached_insight)
                    json_payload = json.dumps({"type": "content", "data": response_text})
                    yield f"data: {json_payload}\n\n"
                    yield f"data: {json.dumps({'type': 'done'})}\n\n"
                    return
            except asyncio.TimeoutError:
                pass
            except Exception as e:
                pass


        # 4. Prompt Construction (Miss)
        data_sample = extract_data_sample(data_json, limit=10)
        
        # Safety: ensure all values are strings (chart_type, sql_query, etc. can be lists in DB)
        def _to_str(val, fallback="N/A"):
            if val is None:
                return fallback
            if isinstance(val, list):
                return ", ".join(str(v) for v in val) if val else fallback
            return str(val)
        
        user_content = construct_user_prompt(
            widget_title=_to_str(widget.title, "Untitled"),
            chart_type=_to_str(widget.chart.chart_type, "chart"),
            sql_query=_to_str(widget.chart.sql_query, "N/A"),
            data_sample=_to_str(data_sample, "No data available")
        )


        messages = [
            SystemMessage(content=SYSTEM_PROMPT),
            HumanMessage(content=user_content)
        ]

        # 5. Streaming Generation & Storage
        full_response = ""
        try:
            # Using Gemini 2.5 Flash Lite for insight generation
            async for chunk in get_llm_3_1_lite().astream(messages):
                content = chunk.content
                # Gemini models can return content as a list of content blocks
                # e.g. [{'type': 'text', 'text': 'actual content'}, ...]
                if isinstance(content, list):
                    parts = []
                    for block in content:
                        if isinstance(block, dict):
                            parts.append(block.get("text", ""))
                        else:
                            parts.append(str(block))
                    content = "".join(parts)
                if content:
                    full_response += content
                    # Use JSON encoding to preserve newlines as \n escape sequences
                    # The frontend should parse: JSON.parse(event.data).content
                    json_payload = json.dumps({"type": "content", "data": content})
                    yield f"data: {json_payload}\n\n"
            
            # Send completion signal
            yield f"data: {json.dumps({'type': 'done'})}\n\n"
            
            # Save to Redis with 1-Hour TTL
            if redis_manager.redis_client and full_response:
                try:
                    await asyncio.wait_for(redis_manager.redis_client.setex(cache_key, 3600, full_response), timeout=1.0)
                except asyncio.TimeoutError:
                    pass
                except Exception as e:
                    pass

        except Exception as e:
            error_payload = json.dumps({"type": "error", "data": str(e)})
            yield f"data: {error_payload}\n\n"
                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        

async def get_widget_insight_text(
    dashboard_id: int,
    widget_id: int,
    user: User,
    force_refresh: bool = False
) -> Optional[str]:
    """
    Get the full insight text for a widget (non-streaming version).
    Returns None if there's an error or no data.
    
    Args:
        user: User object (required for RBAC permission checks)
    """
    try:
        full_insight = ""
        async for chunk in generate_insight_stream(dashboard_id, widget_id, user, force_refresh):
            # Parse the SSE format: "data: {json}\n\n"
            if chunk.startswith("data: "):
                json_str = chunk[6:].strip()
                try:
                    data = json.loads(json_str)
                    if data.get("type") == "content":
                        full_insight += data.get("data", "")
                    elif data.get("type") == "error":
                        return None
                    elif data.get("type") == "done":
                        break
                except json.JSONDecodeError:
                    continue
        
        return full_insight if full_insight else None
    except Exception as e:
        print(f"Error getting widget insight: {e}")
        return None

# Context (Get Eligible Widgets)
@router.get("/dashboards/{dashboard_id}/insights/context",response_model=List[InsightContextResponse],tags=["Dashboard AI Assistant"])
async def get_dashboard_insights_context(
    dashboard_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Returns a list of widgets on the dashboard that are eligible for AI insights.
    Used by the frontend to know where to show the "Summarize" button.
    """
    # Verify Dashboard Ownership/Permissions (RBAC)
    dashboard_check = await db.execute(
        select(Dashboard).where(Dashboard.id == dashboard_id)
    )
    dashboard = dashboard_check.scalar_one_or_none()
    
    if not dashboard:
        raise HTTPException(status_code=404, detail="Dashboard not found")

    permission = await calculate_effective_permission(current_user, dashboard, db)
    if not permission:
        raise HTTPException(status_code=403, detail="Access denied")

    # Fetch Widgets
    stmt = select(DashboardWidget).where(
        DashboardWidget.dashboard_id == dashboard_id
    )
    result = await db.execute(stmt)
    widgets = result.scalars().all()

    # Construct Response
    response = []
    for w in widgets:
        if w.chart_id:
            response.append(InsightContextResponse(
                widget_id=w.id,
                title=w.title
            ))
    
    return response


# Generate (Stream Insights) 

@router.post("/dashboards/{dashboard_id}/widgets/{widget_id}/insights",tags=["Dashboard AI Assistant"])
async def generate_widget_insights(
    dashboard_id: int,
    widget_id: int,
    request_body: InsightGenerationRequest = InsightGenerationRequest(force_refresh=False),
    current_user: User = Depends(get_current_user)
):
    """
    Generates AI insights for a specific widget.
    """
    insight_text = await get_widget_insight_text(
        dashboard_id=dashboard_id,
        widget_id=widget_id,
        user=current_user,
        force_refresh=request_body.force_refresh
    )
    
    if insight_text is None:
        raise HTTPException(status_code=400, detail="Failed to generate insights or no data available.")
        
    return {"insight": insight_text}

# Clear Cache (Maintenance)

@router.delete("/dashboards/{dashboard_id}/insights/cache",status_code=204,tags=["Dashboard AI Assistant"])
async def clear_dashboard_insights_cache(
    dashboard_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Clears all cached insights for every widget on this dashboard.
    Useful if the user suspects the cache is stale or invalid.
    """
    if not redis_manager.redis_client:
        raise HTTPException(status_code=503, detail="Redis unavailable")

    # 1. Verify Ownership via RBAC
    from utils.permissions import calculate_effective_permission
    dashboard_check = await db.execute(
        select(Dashboard).where(Dashboard.id == dashboard_id)
    )
    dashboard = dashboard_check.scalar_one_or_none()
    if not dashboard:
        raise HTTPException(status_code=404, detail="Dashboard not found")
        
    permission = await calculate_effective_permission(current_user, dashboard, db)
    if permission not in ['edit', 'delete']:
        raise HTTPException(status_code=403, detail="Not authorized to clear cache for this dashboard")

    # 2. Get all Widget IDs for this dashboard
    stmt = select(DashboardWidget.id).where(DashboardWidget.dashboard_id == dashboard_id)
    result = await db.execute(stmt)
    widget_ids = result.scalars().all()

    if not widget_ids:
        return # Nothing to clear

    # 3. Find and Delete Keys
    keys_to_delete = []
    
    try:
        for w_id in widget_ids:
            pattern = f"insights:{w_id}:*"
            async for key in redis_manager.redis_client.scan_iter(match=pattern):
                keys_to_delete.append(key)
        
        if keys_to_delete:
            await redis_manager.redis_client.delete(*keys_to_delete)
            print(f"Cleared {len(keys_to_delete)} insight cache keys for Dashboard {dashboard_id}")

    except Exception as e:
        print(f"Error clearing cache: {e}")
        raise HTTPException(status_code=500, detail="Failed to clear cache")

    return 
