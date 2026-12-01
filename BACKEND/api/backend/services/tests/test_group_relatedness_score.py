"""Regression test: a skipped relatedness check must not report a perfect score.

A one-member group skips the relatedness gate -- there is nothing to
compare. The skip was reported as `score=100.0`, and that number was
surfaced verbatim in the API and in the UI as "pre 100 · relatedness 100",
which reads as "this group passed the relatedness check with perfect
confidence".
"""
from __future__ import annotations

from services.connection_groups.pre_relatedness import score_pre_relatedness


class _Conn:
    def __init__(self, cid, company_code="acme"):
        self.id = cid
        self.company_code = company_code
        self.type = "mysql"
        self.connection_name = f"c{cid}"


def test_a_single_member_reports_no_score():
    result = score_pre_relatedness([_Conn(1)])
    assert result.passed is True
    assert result.score is None, (
        "a skipped check must not report a perfect score"
    )
    assert result.signals.get("applicable") is False
    assert "skipped" in (result.message or "").lower()


def test_two_members_are_still_scored():
    result = score_pre_relatedness([_Conn(1), _Conn(2)])
    assert result.score is not None
    assert result.signals.get("applicable") is not False


def test_member_readiness_is_per_connection_not_group_wide():
    from types import SimpleNamespace

    from services.connection_groups.evaluate import apply_member_metakb_readiness

    ready = SimpleNamespace(connection_id=1, connection=SimpleNamespace(type="mysql"), member_status="pending")
    pending = SimpleNamespace(connection_id=2, connection=SimpleNamespace(type="mysql"), member_status="pending")
    document = SimpleNamespace(connection_id=3, connection=SimpleNamespace(type="document"), member_status="pending")
    mkb = SimpleNamespace(
        all_ready=False,
        members=[
            SimpleNamespace(connection_id=1, metadata_ready=True),
            SimpleNamespace(connection_id=2, metadata_ready=False),
        ],
    )

    apply_member_metakb_readiness([ready, pending, document], mkb)

    assert ready.member_status == "active"
    assert pending.member_status == "pending_metakb"
    assert document.member_status == "active", (
        "a document member does not use MetaKB and must stay active"
    )
