"""
Unit tests for DDL dialect detection and dialect-aware parsing.

Covers the changes made to agent1_tables.py:
  - detect_ddl_dialect(): regex-based MySQL / PostgreSQL / generic detection
  - parse_ddl(): dialect routing, correct type rendering, column-yield warning

Does NOT re-test the general parser / classifier / enricher flows already
covered in test_agent1.py.
"""
from __future__ import annotations

import logging

import pytest

from knowledge_base.agents.agent1_tables import detect_ddl_dialect, parse_ddl

# ---------------------------------------------------------------------------
# Sample DDLs
# ---------------------------------------------------------------------------

PG_SERIAL_DDL = """
CREATE TABLE accounts (
    id SERIAL PRIMARY KEY,
    username TEXT NOT NULL,
    email TEXT,
    created_at TIMESTAMP NOT NULL,
    active BOOLEAN DEFAULT TRUE
);
"""

PG_BIGSERIAL_DDL = """
CREATE TABLE events (
    event_id BIGSERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    event_type VARCHAR(100) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL
);
"""

PG_ARRAY_DDL = """
CREATE TABLE posts (
    id SERIAL PRIMARY KEY,
    title TEXT NOT NULL,
    tags TEXT[],
    scores INTEGER[]
);
"""

PG_CAST_DDL = """
CREATE TABLE config (
    id INTEGER PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''::TEXT,
    active BOOLEAN NOT NULL
);
"""

PG_MULTI_TABLE_DDL = """
CREATE TABLE customers (
    customer_id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT,
    created_at TIMESTAMP NOT NULL
);

CREATE TABLE orders (
    order_id BIGSERIAL PRIMARY KEY,
    customer_id INTEGER NOT NULL,
    total NUMERIC(10,2),
    tags TEXT[],
    created_at TIMESTAMPTZ NOT NULL,
    FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
);
"""

MYSQL_BACKTICK_DDL = """
CREATE TABLE `users` (
    `id` INT NOT NULL AUTO_INCREMENT,
    `username` VARCHAR(100) NOT NULL,
    `email` VARCHAR(255),
    `created_at` DATETIME NOT NULL,
    PRIMARY KEY (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""

MYSQL_NO_BACKTICK_DDL = """
CREATE TABLE products (
    id INT NOT NULL AUTO_INCREMENT,
    name VARCHAR(255) NOT NULL,
    price DECIMAL(10,2),
    PRIMARY KEY (id)
);
"""

GENERIC_DDL = """
CREATE TABLE orders (
    order_id INTEGER NOT NULL,
    customer_id INTEGER NOT NULL,
    total DECIMAL(10,2),
    created_at TIMESTAMP,
    PRIMARY KEY (order_id)
);
"""

# Designed to trigger the <80% column-yield warning.
# UNIQUE (col) lines start with \s+UNIQUE (\w — matched by _raw_col_line) but
# are NOT subtracted by _raw_constraint (which only strips UNIQUE KEY, not bare UNIQUE).
# Result: raw_col_count=8, parsed_col_count=3 → yield 37% < 80%.
WARNING_TRIGGER_DDL = """
CREATE TABLE metrics (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    value NUMERIC NOT NULL,
    UNIQUE (name),
    UNIQUE (name, value),
    UNIQUE (id, name),
    UNIQUE (value),
    UNIQUE (id, value)
);
"""


# ---------------------------------------------------------------------------
# detect_ddl_dialect
# ---------------------------------------------------------------------------

class TestDetectDdlDialect:

    def test_serial_returns_postgres(self):
        assert detect_ddl_dialect(PG_SERIAL_DDL) == "postgres"

    def test_bigserial_returns_postgres(self):
        assert detect_ddl_dialect(PG_BIGSERIAL_DDL) == "postgres"

    def test_array_type_returns_postgres(self):
        assert detect_ddl_dialect(PG_ARRAY_DDL) == "postgres"

    def test_cast_operator_returns_postgres(self):
        assert detect_ddl_dialect(PG_CAST_DDL) == "postgres"

    def test_nextval_returns_postgres(self):
        ddl = "CREATE TABLE t (id INTEGER DEFAULT NEXTVAL('seq_t_id'));"
        assert detect_ddl_dialect(ddl) == "postgres"

    def test_auto_increment_returns_mysql(self):
        assert detect_ddl_dialect(MYSQL_NO_BACKTICK_DDL) == "mysql"

    def test_backtick_and_engine_returns_mysql(self):
        assert detect_ddl_dialect(MYSQL_BACKTICK_DDL) == "mysql"

    def test_engine_eq_alone_returns_mysql(self):
        ddl = "CREATE TABLE t (id INT);\nENGINE=InnoDB;"
        assert detect_ddl_dialect(ddl) == "mysql"

    def test_int_unsigned_returns_mysql(self):
        ddl = "CREATE TABLE t (qty INT UNSIGNED NOT NULL);"
        assert detect_ddl_dialect(ddl) == "mysql"

    def test_generic_ddl_returns_generic(self):
        assert detect_ddl_dialect(GENERIC_DDL) == "generic"

    def test_empty_string_returns_generic(self):
        assert detect_ddl_dialect("") == "generic"

    def test_pg_signals_beat_mysql_when_more_numerous(self):
        # Three PG signals (SERIAL, BIGSERIAL, TEXT[]) vs one MySQL (AUTO_INCREMENT)
        mixed = """
CREATE TABLE t (
    id SERIAL PRIMARY KEY,
    ref_id BIGSERIAL NOT NULL,
    tags TEXT[],
    old_id INT AUTO_INCREMENT
);
"""
        assert detect_ddl_dialect(mixed) == "postgres"

    def test_mysql_wins_when_more_mysql_signals(self):
        # Four MySQL signals (backtick x3, AUTO_INCREMENT, ENGINE) vs one PG (SERIAL)
        mixed = """
CREATE TABLE `t` (
    `id` INT NOT NULL AUTO_INCREMENT,
    `name` VARCHAR(100) NOT NULL,
    `code` INT UNSIGNED,
    ref_id SERIAL
) ENGINE=InnoDB;
"""
        assert detect_ddl_dialect(mixed) == "mysql"


# ---------------------------------------------------------------------------
# parse_ddl — PostgreSQL dialect routing
# ---------------------------------------------------------------------------

class TestParseDdlPostgres:

    def test_serial_column_not_dropped(self):
        tables = parse_ddl(PG_SERIAL_DDL)
        assert tables, "Expected at least one table to be parsed"
        col_names = [c["name"] for c in tables[0]["columns"]]
        assert "id" in col_names, f"'id' SERIAL column was dropped. Got: {col_names}"

    def test_all_columns_present_for_serial_table(self):
        tables = parse_ddl(PG_SERIAL_DDL)
        col_names = [c["name"] for c in tables[0]["columns"]]
        for expected in ("id", "username", "email", "created_at", "active"):
            assert expected in col_names, f"Column '{expected}' missing. Got: {col_names}"

    def test_bigserial_column_not_dropped(self):
        tables = parse_ddl(PG_BIGSERIAL_DDL)
        assert tables
        col_names = [c["name"] for c in tables[0]["columns"]]
        assert "event_id" in col_names, f"'event_id' BIGSERIAL column dropped. Got: {col_names}"

    def test_array_columns_not_dropped(self):
        tables = parse_ddl(PG_ARRAY_DDL)
        assert tables
        col_names = [c["name"] for c in tables[0]["columns"]]
        assert "tags" in col_names, f"'tags' TEXT[] column dropped. Got: {col_names}"
        assert "scores" in col_names, f"'scores' INTEGER[] column dropped. Got: {col_names}"

    def test_cast_default_column_not_dropped(self):
        tables = parse_ddl(PG_CAST_DDL)
        assert tables
        col_names = [c["name"] for c in tables[0]["columns"]]
        for expected in ("id", "value", "active"):
            assert expected in col_names, f"Column '{expected}' missing. Got: {col_names}"

    def test_serial_type_not_rendered_as_mysql(self):
        """After fix, SERIAL type must not be corrupted to MySQL syntax."""
        tables = parse_ddl(PG_SERIAL_DDL)
        id_col = next(c for c in tables[0]["columns"] if c["name"] == "id")
        assert "AUTO_INCREMENT" not in id_col["type"], (
            f"SERIAL was rendered using MySQL dialect: {id_col['type']}"
        )

    def test_pg_primary_key_extracted(self):
        tables = parse_ddl(PG_SERIAL_DDL)
        assert "id" in tables[0]["primary_key"]

    def test_pg_multi_table_parses_both(self):
        tables = parse_ddl(PG_MULTI_TABLE_DDL)
        assert len(tables) == 2
        names = {t["table_name"] for t in tables}
        assert names == {"customers", "orders"}

    def test_pg_multi_table_column_counts(self):
        tables = parse_ddl(PG_MULTI_TABLE_DDL)
        customers = next(t for t in tables if t["table_name"] == "customers")
        orders = next(t for t in tables if t["table_name"] == "orders")
        assert len(customers["columns"]) == 4
        assert len(orders["columns"]) == 5

    def test_pg_foreign_key_extracted(self):
        tables = parse_ddl(PG_MULTI_TABLE_DDL)
        orders = next(t for t in tables if t["table_name"] == "orders")
        assert len(orders["foreign_keys"]) == 1
        fk = orders["foreign_keys"][0]
        assert fk["column"] == "customer_id"
        assert fk["ref_table"] == "customers"
        assert fk["ref_column"] == "customer_id"


# ---------------------------------------------------------------------------
# parse_ddl — MySQL regression (existing behaviour must not break)
# ---------------------------------------------------------------------------

class TestParseDdlMysqlRegression:

    def test_backtick_ddl_parses(self):
        tables = parse_ddl(MYSQL_BACKTICK_DDL)
        assert tables
        assert tables[0]["table_name"] == "users"

    def test_mysql_columns_all_present(self):
        tables = parse_ddl(MYSQL_BACKTICK_DDL)
        col_names = [c["name"] for c in tables[0]["columns"]]
        for expected in ("id", "username", "email", "created_at"):
            assert expected in col_names, f"MySQL column '{expected}' missing. Got: {col_names}"

    def test_mysql_no_backtick_parses(self):
        tables = parse_ddl(MYSQL_NO_BACKTICK_DDL)
        assert tables
        assert tables[0]["table_name"] == "products"
        assert len(tables[0]["columns"]) == 3

    def test_generic_ddl_parses(self):
        tables = parse_ddl(GENERIC_DDL)
        assert tables
        assert tables[0]["table_name"] == "orders"
        assert len(tables[0]["columns"]) == 4


# ---------------------------------------------------------------------------
# Column-yield warning (< 80% threshold)
# ---------------------------------------------------------------------------

class TestColumnYieldWarning:

    def test_no_warning_for_clean_pg_ddl(self, caplog):
        with caplog.at_level(logging.DEBUG):
            parse_ddl(PG_SERIAL_DDL)
        yield_warnings = [
            r for r in caplog.records
            if r.levelno == logging.WARNING and "column yield" in r.getMessage().lower()
        ]
        assert not yield_warnings, f"Unexpected column-yield warning: {yield_warnings}"

    def test_no_warning_for_clean_mysql_ddl(self, caplog):
        with caplog.at_level(logging.DEBUG):
            parse_ddl(MYSQL_BACKTICK_DDL)
        yield_warnings = [
            r for r in caplog.records
            if r.levelno == logging.WARNING and "column yield" in r.getMessage().lower()
        ]
        assert not yield_warnings, f"Unexpected column-yield warning: {yield_warnings}"

    def test_warning_fires_when_yield_below_80(self, caplog):
        """
        WARNING_TRIGGER_DDL has 3 real columns and 5 bare UNIQUE (...) constraints.
        The UNIQUE lines inflate _raw_col_line count (they start with \\s+UNIQUE, a \\w token)
        but are NOT subtracted by _raw_constraint (which only strips UNIQUE KEY, not bare UNIQUE).
        raw_col_count=8, parsed_col_count=3 → yield ~37% < 80% → warning must fire.
        """
        with caplog.at_level(logging.WARNING):
            parse_ddl(WARNING_TRIGGER_DDL)
        yield_warnings = [
            r for r in caplog.records
            if r.levelno == logging.WARNING and "column yield" in r.getMessage().lower()
        ]
        assert yield_warnings, (
            "Expected a column-yield warning for inflated-constraint DDL, but none was logged. "
            f"All warnings: {[r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]}"
        )
