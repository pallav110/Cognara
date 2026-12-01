"""Conversational Agent — handles company info, informational, and time queries in-graph.

Uses a lightweight LLM with 3 state-read tools for ReAct-style reasoning.
All tools are pure state reads — no DB or Qdrant calls at runtime.
"""
import asyncio
import logging
from typing import Any

from langchain_core.tools import tool
from langchain_core.messages import ToolMessage
from langchain_core.callbacks.manager import adispatch_custom_event

from nlsql.agent_core.state import SQLAgentState
from services.llm_provider import get_llm_lite

_log = logging.getLogger(__name__)


def _build_system_prompt(state: SQLAgentState, query: str) -> str:
    """Build system prompt with persona context."""
    user_name = state.get("user_name", "")
    company_context = state.get("company_context", {})
    user_context = state.get("user_context", {})
    
    prompt_parts = [
        "You are Ally, a helpful AI data assistant.",
    ]
    
    if user_name:
        prompt_parts.append(f"The user's name is {user_name}.")
    
    if company_context:
        name = company_context.get("name", "")
        desc = company_context.get("description", "")
        if name:
            prompt_parts.append(f"You are assisting with data for {name}.")
        if desc:
            prompt_parts.append(f"Company context: {desc}")
    
    if user_context:
        role = user_context.get("role", "")
        team = user_context.get("team", "")
        if role:
            prompt_parts.append(f"User role: {role}")
        if team:
            prompt_parts.append(f"Team: {team}")
    
    prompt_parts.extend([
        "",
        "You can use the available tools to help answer the user's question.",
        "",
        "IMPORTANT: Always use tools for these specific question types:",
        "- Company questions: 'what company is this?', 'tell me about this company', 'what does this company do?'",
        "- Data questions: 'what tables do you have?', 'what data is available?'",
        "- Time questions: 'what time is it?', 'what's today's date?'",
        "",
        "For these questions, you MUST call the appropriate tool before answering.",
        "For general conversation (greetings, thanks, etc.), answer directly without tools.",
        "",
        f"User query: {query}",
    ])

    return "\n".join(prompt_parts)


def build_conversational_tools(state: SQLAgentState) -> list:
    """Build @tool-decorated functions that close over state."""
    
    @tool
    def get_company_context() -> str:
        """Get information about the company/organization.
        
        Use this when the user asks about the company itself, such as:
        - "What is this organization?"
        - "Tell me about the company"
        - "What does this company do?"
        """
        company_context = state.get("company_context", {})
        _log.info("[conversational_agent] get_company_context called with company_context: %s", company_context)
        
        if not company_context:
            _log.warning("[conversational_agent] No company_context available in state")
            return "No company information available."
        
        name = company_context.get("name", "Unknown Company")
        description = company_context.get("description", "No description available.")
        technical_context = company_context.get("technical_context", "")
        
        result = f"Company: {name}\nDescription: {description}"
        if technical_context:
            result += f"\nTechnical Context: {technical_context}"
        
        _log.info("[conversational_agent] get_company_context returning: %s", result)
        return result
    
    @tool
    def get_available_tables() -> str:
        """Get the list of available tables and their descriptions.
        
        Use this when the user asks about available data, tables, or metrics, such as:
        - "What tables do you have?"
        - "What data is available?"
        - "Tell me about the database"
        """
        kb_tables = state.get("kb_table_descriptions", [])
        effective_tables = state.get("effective_tables", [])
        
        if not kb_tables and not effective_tables:
            return "No table information available."
        
        # Build table list with descriptions
        table_lines = []
        
        # First add tables from KB descriptions
        for table in kb_tables:
            table_name = table.get("table", "")
            purpose = table.get("business_purpose", "")
            if table_name:
                if purpose:
                    table_lines.append(f"- {table_name}: {purpose}")
                else:
                    table_lines.append(f"- {table_name}")
        
        # Add any effective tables not in KB descriptions
        kb_table_names = {t.get("table", "").lower() for t in kb_tables}
        for table_name in effective_tables:
            if table_name.lower() not in kb_table_names:
                table_lines.append(f"- {table_name}")
        
        if not table_lines:
            return "No tables available."
        
        return "Available tables:\n" + "\n".join(table_lines[:50])  # Cap at 50
    
    @tool
    def get_current_time() -> str:
        """Get the user's current local time and timezone.
        
        Use this when the user asks about time or date, such as:
        - "What time is it?"
        - "What's the current date?"
        - "What time is it now?"
        """
        user_time_context = state.get("user_time_context", "")
        if user_time_context:
            return f"Current time context: {user_time_context}"
        return "Current time information is not available."
    
    return [get_company_context, get_available_tables, get_current_time]


async def conversational_agent_node(state: SQLAgentState) -> dict:
    """Conversational agent for company info, informational, and time queries.
    
    Uses lightweight LLM with tool binding for ReAct-style reasoning.
    Max 2 LLM calls: one to decide, one to answer after tool results.
    """
    query = state.get("query", "")
    
    # ── Stream reasoning about the query ───────────────────────────────────
    try:
        await adispatch_custom_event("conversational_reasoning_start", {})
        
        reasoning_prompt = f"""
        Analyze this query and explain how I'll respond: "{query}"
        
        Consider:
        1. Is this asking about company information?
        2. Is this asking about available data/tables?
        3. Is this asking about time?
        4. Or is this general conversation?
        
        Keep it brief and friendly.
        """
        
        reasoning_messages = [
            {"role": "system", "content": "You are a helpful AI assistant explaining your approach. Be brief and friendly."},
            {"role": "user", "content": reasoning_prompt},
        ]
        
        async for chunk in get_llm_lite().astream(reasoning_messages):
            content = getattr(chunk, "content", "") or ""
            if content:
                await adispatch_custom_event("conversational_reasoning_token", {"content": content})
                await asyncio.sleep(0)
                
    except Exception as e:
        # Don't fail the whole node if streaming has issues
        pass
    
    # Build tools that close over state
    tools = build_conversational_tools(state)
    tools_by_name = {t.name: t for t in tools}
    
    # Bind tools to lite LLM
    llm = get_llm_lite().bind_tools(tools)
    
    # Build system prompt
    system_prompt = _build_system_prompt(state, query)
    
    # Initial call to decide if tools needed
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": query},
    ]
    
    response = await llm.ainvoke(messages)
    _log.info("[conversational_agent] LLM response: %s", response)
    
    # Check if tool calls were made
    tool_calls = response.tool_calls if hasattr(response, "tool_calls") else []
    _log.info("[conversational_agent] Tool calls detected: %s", tool_calls)
    
    if tool_calls:
        # Execute tools and get results
        messages.append(response)
        
        for tool_call in tool_calls:
            tool_name = tool_call.get("name", "")
            tool_args = tool_call.get("args", {})
            tool_id = tool_call.get("id", "")
            
            if tool_name in tools_by_name:
                try:
                    result = tools_by_name[tool_name].invoke(tool_args)
                except Exception as e:
                    result = f"Error executing {tool_name}: {str(e)}"
            else:
                result = f"Tool {tool_name} not found."
            
            messages.append(ToolMessage(content=result, tool_call_id=tool_id))
        
        # Second call with tool results
        final_response = await llm.ainvoke(messages)
        answer = final_response.content if hasattr(final_response, "content") else str(final_response)
        _log.info("[conversational_agent] Final answer after tools: %s", answer)
    else:
        # Direct answer without tools
        answer = response.content if hasattr(response, "content") else str(response)
        _log.info("[conversational_agent] Direct answer without tools: %s", answer)
    
    _log.info("[conversational_agent] Returning final_response: %s", answer)
    return {
        "final_response": answer,
        "orchestrator_exit": "direct_answer",
        "generated_sql": "",
        "query_result": None,
    }
