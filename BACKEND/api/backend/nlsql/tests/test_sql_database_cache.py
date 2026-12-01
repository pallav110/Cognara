"""Tests for shared SQLDatabase cache helpers."""

from nlsql.agent_core.tools import (
    cache_sql_database,
    get_cached_sql_database,
    invalidate_langchain_db_cache,
    register_langchain_db,
    sql_database_cache_key,
)


def test_sql_database_cache_key_is_stable_for_table_order():
    key_a = sql_database_cache_key(
        "ds-key",
        schema="olist_test",
        include_tables=["orders", "customers"],
        lazy_table_reflection=True,
    )
    key_b = sql_database_cache_key(
        "ds-key",
        schema="olist_test",
        include_tables=["customers", "orders"],
        lazy_table_reflection=True,
    )
    assert key_a == key_b


def test_sql_database_cache_reuse_and_invalidation():
    cache_key = sql_database_cache_key(
        "ds-key",
        schema="olist_test",
        include_tables=None,
        lazy_table_reflection=True,
    )
    sentinel = object()
    cache_sql_database(cache_key, sentinel)
    register_langchain_db(42, sentinel)

    assert get_cached_sql_database(cache_key) is sentinel

    invalidate_langchain_db_cache(datasource_key="ds-key")
    assert get_cached_sql_database(cache_key) is None
