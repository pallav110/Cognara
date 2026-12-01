"""Parent-session interrupt persist keeps the card body (markdown / questions)."""
from proactive_engine.engine import interrupt_persist_payload


def test_flattens_nested_payload_markdown():
    event = {
        "type": "interrupt_request",
        "interrupt_type": "plan_clarification",
        "question": "A few questions before I build your plan",
        "payload": {
            "type": "plan_clarification",
            "question": "A few questions before I build your plan",
            "markdown": "- Which jobs?\n- Revenue or bookings?",
            "questions": [{"question_text": "Which jobs?"}],
        },
    }
    out = interrupt_persist_payload(event, question="A few questions before I build your plan", itype="clarification")
    assert out["type"] == "plan_clarification"
    assert out["markdown"] == "- Which jobs?\n- Revenue or bookings?"
    assert out["questions"] == [{"question_text": "Which jobs?"}]


def test_plan_preview_keeps_plan_markdown():
    event = {
        "interrupt_type": "plan_preview",
        "question": "Here's my query plan",
        "payload": {
            "type": "plan_preview",
            "plan_markdown": "1. Filter jobs\n2. Sum revenue",
            "steps_summary": [{"label": "Filter jobs"}],
        },
    }
    out = interrupt_persist_payload(event, question="Here's my query plan", itype="plan_preview")
    assert out["type"] == "plan_preview"
    assert out["plan_markdown"] == "1. Filter jobs\n2. Sum revenue"
    assert out["steps_summary"] == [{"label": "Filter jobs"}]


def test_stub_event_still_has_type_and_question():
    out = interrupt_persist_payload(None, question="Which region?", itype="clarification")
    assert out == {"type": "clarification", "question": "Which region?"}
