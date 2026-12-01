-- Migration: 20260429_028_connection_table_preferences_enrichment_columns
-- Description: Add KB enrichment columns to connection_table_preferences
--              to store LLM-generated table/column/join descriptions from the KB pipeline.

ALTER TABLE connection_table_preferences
    ADD COLUMN table_desc   TEXT      NULL  AFTER table_comment  COMMENT 'LLM-generated table description from Agent 1',
    ADD COLUMN columns_json LONGTEXT  NULL  AFTER table_desc     COMMENT 'JSON map of column_name -> {datatype, description} from Agent 2',
    ADD COLUMN joins_json   LONGTEXT  NULL  AFTER columns_json   COMMENT 'JSON array of join info [{join_sql, join_desc, target_table}] from Agent 3';
