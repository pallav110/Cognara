# SQL Migrations

This repo uses explicit SQL migration files for deployment handoff.

Application startup no longer runs schema creation or `ALTER TABLE` statements.
Schema changes must be applied explicitly before the backend build is started.

There is no Alembic or framework-managed migration system in the project today.

## Execution Order

Run these files in order:

1. `migrations/sql/20260319_001_persona_foundation.sql`
2. `migrations/sql/20260319_002_user_department_assignments.sql`
3. `migrations/sql/20260319_003_onboarding_and_table_preferences.sql`
4. `migrations/sql/20260319_004_generic_tasks_api.sql`
5. `migrations/sql/20260320_005_persona_category_documents.sql`
6. `migrations/sql/20260321_006_prompt_layers.sql`
7. `migrations/sql/20260323_007_legacy_startup_schema.sql`
8. `migrations/sql/20260324_008_select_all_available_tables.sql`
9. `migrations/sql/20260325_009_chat_message_thought_process.sql`
10. `migrations/sql/20260326_010_global_runtime_settings.sql`
11. `migrations/sql/20260331_011_work_category_documents.sql`
12. `migrations/sql/20260331_012_agent_pipeline_foundation.sql`
13. `migrations/sql/20260331_013_company_profile_fields.sql`
14. `migrations/sql/20260401_014_company_configs_reconcile.sql`
15. `migrations/sql/20260402_016_file_ingestion_metadata.sql`

## Example Commands

Using a local MySQL client:

```bash
mysql -h <host> -u <user> -p<password> <database_name> < migrations/sql/20260319_001_persona_foundation.sql
mysql -h <host> -u <user> -p<password> <database_name> < migrations/sql/20260319_002_user_department_assignments.sql
mysql -h <host> -u <user> -p<password> <database_name> < migrations/sql/20260319_003_onboarding_and_table_preferences.sql
mysql -h <host> -u <user> -p<password> <database_name> < migrations/sql/20260319_004_generic_tasks_api.sql
mysql -h <host> -u <user> -p<password> <database_name> < migrations/sql/20260320_005_persona_category_documents.sql
mysql -h <host> -u <user> -p<password> <database_name> < migrations/sql/20260321_006_prompt_layers.sql
mysql -h <host> -u <user> -p<password> <database_name> < migrations/sql/20260323_007_legacy_startup_schema.sql
mysql -h <host> -u <user> -p<password> <database_name> < migrations/sql/20260324_008_select_all_available_tables.sql
mysql -h <host> -u <user> -p<password> <database_name> < migrations/sql/20260325_009_chat_message_thought_process.sql
mysql -h <host> -u <user> -p<password> <database_name> < migrations/sql/20260326_010_global_runtime_settings.sql
mysql -h <host> -u <user> -p<password> <database_name> < migrations/sql/20260331_011_work_category_documents.sql
mysql -h <host> -u <user> -p<password> <database_name> < migrations/sql/20260331_012_agent_pipeline_foundation.sql
mysql -h <host> -u <user> -p<password> <database_name> < migrations/sql/20260331_013_company_profile_fields.sql
mysql -h <host> -u <user> -p<password> <database_name> < migrations/sql/20260401_014_company_configs_reconcile.sql
mysql -h <host> -u <user> -p<password> <database_name> < migrations/sql/20260402_016_file_ingestion_metadata.sql
```

Using the local Docker Compose MySQL container from this repo:

```bash
docker compose exec -T mysql mysql -uroot -proot spxbiai < migrations/sql/20260319_001_persona_foundation.sql
docker compose exec -T mysql mysql -uroot -proot spxbiai < migrations/sql/20260319_002_user_department_assignments.sql
docker compose exec -T mysql mysql -uroot -proot spxbiai < migrations/sql/20260319_003_onboarding_and_table_preferences.sql
docker compose exec -T mysql mysql -uroot -proot spxbiai < migrations/sql/20260319_004_generic_tasks_api.sql
docker compose exec -T mysql mysql -uroot -proot spxbiai < migrations/sql/20260320_005_persona_category_documents.sql
docker compose exec -T mysql mysql -uroot -proot spxbiai < migrations/sql/20260321_006_prompt_layers.sql
docker compose exec -T mysql mysql -uroot -proot spxbiai < migrations/sql/20260323_007_legacy_startup_schema.sql
docker compose exec -T mysql mysql -uroot -proot spxbiai < migrations/sql/20260324_008_select_all_available_tables.sql
docker compose exec -T mysql mysql -uroot -proot spxbiai < migrations/sql/20260325_009_chat_message_thought_process.sql
docker compose exec -T mysql mysql -uroot -proot spxbiai < migrations/sql/20260326_010_global_runtime_settings.sql
docker compose exec -T mysql mysql -uroot -proot spxbiai < migrations/sql/20260331_011_work_category_documents.sql
docker compose exec -T mysql mysql -uroot -proot spxbiai < migrations/sql/20260331_012_agent_pipeline_foundation.sql
docker compose exec -T mysql mysql -uroot -proot spxbiai < migrations/sql/20260331_013_company_profile_fields.sql
docker compose exec -T mysql mysql -uroot -proot spxbiai < migrations/sql/20260401_014_company_configs_reconcile.sql
docker compose exec -T mysql mysql -uroot -proot spxbiai < migrations/sql/20260402_016_file_ingestion_metadata.sql
```

## One-Shot Runner

There is also a checked-in runner that applies the SQL files and records them in
`schema_migrations`:

```bash
python3 backend/scripts/run_sql_migrations.py
```

The runner is tolerant of additive statements that may already exist from the
old startup path, such as duplicate-column or duplicate-index cases, and then
marks the file in `schema_migrations`.

For a blank local database only, you can create model tables first and then apply
the SQL files:

```bash
python3 backend/scripts/run_sql_migrations.py --create-model-tables
```

## Notes

- Scripts are additive and designed to avoid deleting existing data.
- They are intended for MySQL 8.
- DevOps should run them against UAT/Prod before deploying the matching backend build.
- `20260323_007_legacy_startup_schema.sql` captures schema mutations that previously happened inside app startup.
- `20260324_008_select_all_available_tables.sql` is a data migration that flips system-managed available table preferences to `is_selected = 1` while preserving manual user selections.
- `20260325_009_chat_message_thought_process.sql` adds persisted `thought_process` storage to `chat_messages` so FE can save assistant reasoning summaries alongside each chat message.
- `20260326_010_global_runtime_settings.sql` creates encrypted storage for superadmin-managed third-party runtime provider settings.
- `20260331_011_work_category_documents.sql` adds uploaded file storage for persona categories so category APIs can attach and manage supporting documents.
- `20260331_012_agent_pipeline_foundation.sql` adds durable agent workflow state so future agentic pipelines store run, step, and event history in MySQL while RabbitMQ remains transport-only.
- `20260331_013_company_profile_fields.sql` adds richer company profile fields to `company_configs` so superadmin company create/update flows can support industry, website, and address.
- `20260401_014_company_configs_reconcile.sql` repairs older `company_configs` tables where the richer profile fields from `20260331_013_company_profile_fields.sql` did not get added successfully.
- `20260402_016_file_ingestion_metadata.sql` adds metadata-only persistence for CSV/XLSX/Google Sheet ingestion, parse jobs, detected tables/columns, refresh runs, warnings, and safe query audit logs without storing raw customer rows.
- `backend/scripts/run_sql_migrations.py` stores applied-file state in `schema_migrations` and protects against checksum drift.
