# PROACTIVE AI Docs Cleanup Analysis

**Date**: 2026-10-14
**Total Files**: 151 (144 .md, 4 .csv, 2 .pdf, 1 .txt)
**Working Directory**: /home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/docs

## 📁 Directory Structure Analysis

```text
transformer_papers/          # 1 directory
admin-knowledge-health-api.md           10.7K
admin-knowledge-health-frontend-handbook.md  4.1K
admin-query-playground-api.md         18.2K
admin-query-playground-frontend-handbook.md  22.3K
agent11-removal.md                    16.0K
agent-pipeline-api.md                 3.6K
ai-stream-error-handling.md           3.2K
...
```

## 🗂️ Categorization Approach

I'll categorize all 151 files based on:
- Content type (architecture reference, handbook, audit report, API spec, etc.)
- Likely essential vs. nice-to-have
- Redundancy with other files
- Date/relevance indicators in filenames

## ✅ ESSENTIAL KEEP (Priority 1)

These are critical architectural/audit documents referenced in our conversation:

| File | Size | Purpose | Keep |
|------|------|---------|------|
| PROACTIVEAI_AUDIT_SUMMARY.md | 3.6K | High-level audit summary ✅ | YES |
| PROACTIVEAI_MODULE_DISCONNECTION_MAP.md | 6.4K | Module disconnection map ✅ | YES |
| PROACTIVEAI_DATA_FLOW_MAP.md | 11.3K | Data flow map ✅ | YES |
| product-overview.md | 16.1K | Product overview ✅ | YES |
| PROACTIVE_ENGINE_COMPLETE_FLOW.md | 14.5K | Complete flow documentation ✅ | YES |
| PROACTIVEAI_TEAM_PRODUCT_JOURNEY_AND_TASK_PLAN.md | 41.6K | Team/product journey ✅ | YES |
| PROACTIVE_BACKEND_Cleanup_Plan.md | 10.4K | Backend cleanup plan ✅ (just created) | YES |
| PROACTIVEAI_SYSTEM_EVALUATION_AND_BOTTLENECK_PLAN_FOR_VIGNESH.md | 25.6K | System evaluation ✅ | YES |
| PROACTIVEAI_CURRENT_STATE_AUDIT_AND_ALIGNED_FIX_PLAN.md | 46.6K | Current state + fix plan ✅ | YES |

## 📖 LEGITIMATE REFERENCE HANDBOOKS (Keep - Second Priority)

These appear to be well-documented reference materials:

| File Category | Files |
|--------------|-------|
| **API Specifications** | auth-api.md, auth-session-revocation.md, kb-database-diagram-frontend-handbook.md, kb-retrieval-contract-audit.md, kb-retrieval-field-audit-instructions.md, kb-retrieval-ingestion-strategy.md, readable-knowledge-export.md, report-pinning-api.md |
| **KB Governance** | admin-knowledge-health-api.md, KB_GOVERNED_PIPELINE_API_CONTRACT.md, KB_GOVERNED_PIPELINE_FRONTEND_HANDOFF.md, kb-ingestion-retrieval-gap-audit.md, KB_PIPELINE_FRONTEND_INTEGRATION_FIXED.md, KB_Pipeline_Updated_Segmented_Plan_Review.md, KB_Pipeline_Product_Intelligence_Run_Notes.md, KB_PIPELINE_STATUS_ENDPOINTS.md |
| **NLSQL / NL→SQL** | ai-stream-error-handling.md, nlsql-join-grounding-root-cause-and-fixes.md, nlsql-sse-agentstep-alignment.md, simple-nlsql-control-law.md, simple-nlsql-core-problem.md, simple-nlsql-cursor-gap.md, simple-nlsql-cursor-loop-impl.md, simple-nlsql-cursor-simplify.md, simple-nlsql-fallback-option-a-plan.md, simple-nlsql-frontend-handbook.md, simple-nlsql-implementation-eval.md, simple-nlsql-next-steps.md, simple-nlsql-path-switching-plan.md, simple-nlsql-phase3-quality.md, simple-nlsql-phase4-hotfix-plan.md, simple-nlsql-phased-implementation.md |
| **KB Pipeline** | file-ingestion-architecture.md, KB_PIPELINE_FRONTEND_INTEGRATION_FIXED.md, kb-pipeline-product-intelligence-run-notes.md, kb-pipeline-progress-retry-api.md, kb-pipeline-roadmap.md, kb-pipeline-status-endpoints.md |
| **Connection Groups** | connection-groups-join-graph-plan.md, connection-sharing-frontend-handbook.md |
| **Dashboards / Widgets** | dashboard-cover-frontend-handbook.md, dashboard-widget-placement-ai.md, dashboard-widget-placement-frontend-handbook.md, dashboard-widget-refresh-intervals-frontend-handbook.md |
| **Product Roadmap** | nl2sql-kb-improvement-roadmap.md, nl2sql-kb-plan-v2.md, nl2sql-kb-task-checklist.md, spx-bi-platform-end-to-end-flow-and-roadmap.md, THREE_BRANCH_KB_CONSOLIDATION_AUDIT.md |

## 📁 SUGGESTED ORGANIZATION STRUCTURE

### Create these subdirectories:

```bash
/docs/
├── core/                    # Core architecture documents (keep at root)
│   ├── data_flow_map.md
│   ├── module_disconnection_map.md
│   └── audit_summary.md
├── api/                     # API specifications
│   ├── auth/
│   ├── kb/
│   ├── metakb/
│   └── nlsql/
├── handbooks/               # Reference handbooks (organized by topic)
│   ├── kb-governance/
│   ├── nlsql-implementation/
│   ├── dashboards/
│   └── connection-groups/
├── roadmaps/                # Planning documents
│   ├── kb-improvement-roadmap.md
│   ├── product-overview.md
│   └── system-evaluation-and-bottleneck-plan.md
├── backend-cleanup/         # Cleanup-specific docs
│   └── PROACTIVE_BACKEND_Cleanup_Plan.md
└── data/                    # Dataset/CSV files (separate)
    └── grounding_eval_golden_dataset/
```

## 🗑️ CANDIDATES FOR ARCHIVING/REMOVAL (Low Priority)

### 📄 Likely Redundant/Outdated:

```text
# Audit summary duplicates (3 files):
PROACTIVEAI_AUDIT_SUMMARY.md
PROACTIVEAI_MODULE_DISCONNECTION_MAP.md  
PROACTIVEAI_CURRENT_STATE_AUDIT_AND_ALIGNED_FIX_PLAN.md

# Multiple roadmap/planning files (may have overlapping info):
ProactiveAI_Consolidated_Improvement_Roadmap.md
PROACTIVEAI_SYSTEM_EVALUATION_AND_BOTTLENECK_PLAN_FOR_VIGNESH.md
PROACTIVEAI_TEAM_PRODUCT_JOURNEY_AND_TASK_PLAN.md

# Duplicate handbooks (same topic, different naming):
# Example patterns:
admin-knowledge-health-api.md + admin-knowledge-health-frontend-handbook.md
admin-query-playground-api.md + admin-query-playground-frontend-handbook.md
document-intelligence-frontend-handbook.md + document-intelligence-jev-plan.md
document-intelligence-multi-upload-frontend-handbook.md
feedback-assumptions-frontend-handbook.md
feedback_export_import_refactoring_plan.md + feedback_export_import_refactoring_plan_v2.md
feedback_assumptions-frontend-handbook.md
FRONTEND_HANDOFF_CONNECTION_HEALTH.md

# Old/outdated:
agent11-removal.md
CHESS_Value_Grounding_Architecture_Review.md
kb-run-d8f0a221b3244f4a-problems.md

# Dataset/CSV files (not documentation):
grounding_eval_golden_dataset - Sheet1.csv
grounding_eval_golden_dataset - Sheet1 (1).csv
grounding_eval_golden_dataset - Sheet1 (3).csv
grounding_eval_golden_dataset - Sheet1 (4).csv

# Large PDFs (may not be essential):
research_ppr.pdf (3.8M)
retrieval_test_knowledge_base_and_qa_1790147938680.pdf (15.2K)

# Potentially outdated:
KB_PIPELINE_FRONTEND_INTEGRATION_FIXED.md  (has "_FIXED" in name - may indicate outdated version)
kb-pipeline-status-endpoints.md  (status endpoints may have changed)
kb-ingestion-retrieval-gap-audit.md  (audit - may supersede)
```

## 📋 RECOMMENDED ACTIONS

### Phase 1: Immediate Organization (Complete this session)

1. **Create directory structure**:
   ```bash
   mkdir -p /home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/docs/core
   mkdir -p /home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/docs/api
   mkdir -p /home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/docs/handbooks
   mkdir -p /home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/docs/roadmaps
   mkdir -p /home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/docs/backend-cleanup
   mkdir -p /home/spxlpt133/Desktop/PROACTIVE/BACKEND/api/docs/data
   ```

2. **Move core essentials to /core/**:
   - PROACTIVEAI_AUDIT_SUMMARY.md → core/
   - PROACTIVEAI_MODULE_DISCONNECTION_MAP.md → core/
   - PROACTIVEAI_DATA_FLOW_MAP.md → core/
   - product-overview.md → core/
   - PROACTIVE_ENGINE_COMPLETE_FLOW.md → core/

3. **Move handbooks to /handbooks/**** (group by topic):
   - kb-governance/: KB_GOVERNED_PIPELINE_*.md, kb-retrieval-*.md
   - nlsql-implementation/: simple-nlsql-*.md, nlsql-*.md, ai-stream-error-handling.md
   - dashboards/: dashboard-*.md
   - connection-groups/: connection-groups-*.md
   - feedback/: feedback_export_import_*.md

4. **Move roadmaps to /roadmaps/****:
   - ProactiveAI_Consolidated_Improvement_Roadmap.md
   - PROACTIVEAI_SYSTEM_EVALUATION_AND_BOTTLENECK_PLAN_FOR_VIGNESH.md
   - PROACTIVEAI_TEAM_PRODUCT_JOURNEY_AND_TASK_PLAN.md

5. **Move data/CSVs to /data/****:
   - grounding_eval_golden_dataset - Sheet1.csv
   - grounding_eval_golden_dataset - Sheet1 (1).csv
   - grounding_eval_golden_dataset - Sheet1 (3).csv
   - grounding_eval_golden_dataset - Sheet1 (4).csv

6. **Move PDFs to archive** or assess importance:
   - research_ppr.pdf
   - retrieval_test_knowledge_base_and_qa_1790147938680.pdf

### Phase 2: Remove Truly Unnecessary

After organizing, identify and remove/archive:
- Duplicate handbooks (same topic, different naming)
- Files with "_FIXED" in name (likely superseded)
- Old audit/removal docs (agent11-removal.md, CHESS_Value_Grounding_Architecture_Review.md)
- Truly outdated KB pipeline docs

### Phase 3: Document Naming Convention

After cleanup, establish consistent naming:
- kebab-case: `kb-governance-contract.md` 
- snake_case avoided
- Include version/date where helpful
- Front matter for frequently referenced docs

---

## 🔍 Key Observations

1. **Heavy frontend handbook presence**: ~20+ files with "frontend-handbook" in name
   - Many are likely useful for frontend devs but could be grouped
   
2. **KB pipeline is well-documented**: 15+ files specifically about KB governance
   - Some may have overlapping info - consolidate

3. **NLSQL has extensive documentation**: 20+ files about simple-nlsql implementations
   - Many seem to be phased implementation plans - keep most relevant

4. **Audit/review culture**: Multiple files with "audit", "review", "plan" in names
   - These are the audit trail we've been working from
   - Keep the most recent/relevant ones

5. **2 PDF files**: Large files (3.8M + 15.2K)
   - research_ppr.pdf may have valuable research
   - retrieval_test_knowledge_base_and_qa_*.pdf may be test data

---

## 📦 Proposed File Movement Commands

```bash
# Create directories
mkdir -p core api handbooks roadmaps backend-cleanup data

# Move core essentials
mv PROACTIVEAI_AUDIT_SUMMARY.md core/
mv PROACTIVEAI_MODULE_DISCONNECTION_MAP.md core/
mv PROACTIVEAI_DATA_FLOW_MAP.md core/
mv product-overview.md core/
mv PROACTIVE_ENGINE_COMPLETE_FLOW.md core/

# Move handbooks (examples)
mv admin-knowledge-health-api.md api/kb/
mv admin-knowledge-health-frontend-handbook.md handbooks/kb-governance/
mv KB_GOVERNED_PIPELINE_API_CONTRACT.md api/kb/
mv KB_GOVERNED_PIPELINE_FRONTEND_HANDOFF.md handbooks/kb-governance/
# ... continue for all handbook-category files

# Move roadmaps
mv ProactiveAI_Consolidated_Improvement_Roadmap.md roadmaps/
mv PROACTIVEAI_SYSTEM_EVALUATION_AND_BOTTLENECK_PLAN_FOR_VIGNESH.md roadmaps/
mv PROACTIVEAI_TEAM_PRODUCT_JOURNEY_AND_TASK_PLAN.md roadmaps/

# Move CSVs to data
mv "grounding_eval_golden_dataset - Sheet1.csv" data/
mv "grounding_eval_golden_dataset - Sheet1 (1).csv" data/
mv "grounding_eval_golden_dataset - Sheet1 (3).csv" data/
mv "grounding_eval_golden_dataset - Sheet1 (4).csv" data/

# Assess PDFs individually
# research_ppr.pdf - keep at root or move to data/docs
# retrieval_test_knowledge_base_and_qa_1790147938680.pdf - keep at root or move to data/docs
```

---

## ❓ Questions for Your Direction

**Before I proceed with the actual file movements:**

1. **Do you want me to start moving files** based on this categorization?
2. **Should I keep certain PDFs** at root level (research_ppr.pdf, retrieval_test_...)?
3. **Are there specific files** you definitely want to keep at root level?
4. **Do you prefer different** categorization than what I proposed?

Let me know and I'll proceed with the actual file organization based on your guidance. The categorization above is based on filename patterns and my understanding of the project from our audit conversation.

**My default recommendation**: Start with Phase 1 organization (creating directories and moving files into categories), then we can refine in Phase 2 based on your feedback.