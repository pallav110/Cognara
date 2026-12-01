-- Migration: widen readable summary text columns
-- The aggregate markdown can exceed the 65 535-byte TEXT cap once a company
-- has more than ~30 summarized documents (each per-doc summary is ~1-3 KB
-- and the aggregate is the concatenation of all of them). Widen both the
-- aggregate and the per-document summary to MEDIUMTEXT (~16 MB) which is
-- generous enough that we will never hit it in practice.

ALTER TABLE company_readable_summary
    MODIFY markdown MEDIUMTEXT NULL;

ALTER TABLE company_config_documents
    MODIFY readable_summary MEDIUMTEXT NULL;
