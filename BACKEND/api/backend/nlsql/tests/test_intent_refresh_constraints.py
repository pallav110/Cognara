from nlsql.intent_refresh import merge_preserved_constraints


def test_clarification_preserves_existing_time_entity_and_filter_constraints():
    previous = {
        "metric": "orders",
        "time_range": "2018",
        "key_entities": ["customers"],
        "dimensions": ["city"],
        "filters": ["status = paid"],
    }
    refreshed = {
        "metric": "number of orders",
        "time_range": "",
        "key_entities": [],
        "dimensions": [],
        "filters": [],
    }
    merged = merge_preserved_constraints(previous, refreshed)
    assert merged["metric"] == "number of orders"
    assert merged["time_range"] == "2018"
    assert merged["key_entities"] == ["customers"]
    assert merged["dimensions"] == ["city"]
    assert merged["filters"] == ["status = paid"]


def test_clarification_replaces_filter_for_same_column_without_duplication():
    merged = merge_preserved_constraints(
        {"filters": ["status = pending", "country = India"]},
        {"filters": ["status = completed"]},
    )
    assert merged["filters"] == ["country = India", "status = completed"]
