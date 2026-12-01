from nlsql.streaming import _apply_answer_authority_label


def test_provisional_schema_answer_is_labelled_after_sql_execution():
    labelled = _apply_answer_authority_label(
        "The total is **42**.",
        authority="provisional_schema",
        ran_sql=True,
    )

    assert "I worked this out from the available records" in labelled
    assert "What rule should I use for this measure in your business?" in labelled
    assert "The total is **42**." in labelled


def test_approved_or_non_sql_response_is_not_labelled_provisional():
    assert _apply_answer_authority_label(
        "The total is **42**.", authority="approved", ran_sql=True
    ) == "The total is **42**."
    assert _apply_answer_authority_label(
        "Please clarify.", authority="provisional_schema", ran_sql=False
    ) == "Please clarify."
