"""Thread ordering and failure recovery; no live X or OpenAI requests."""

from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from packages.database import models as m
from packages.providers import x_api
from packages.shared import x_publishing as service
from packages.shared.config import settings
from packages.shared.market_brief import IST, Inputs, render, render_thread

NOW = datetime(2026, 12, 1, 8, 30, tzinfo=IST)
URL = "https://www.nseindia.in/market-data"


@pytest.fixture
def evidence(monkeypatch):
    monkeypatch.setattr(m, "now", lambda: NOW)
    monkeypatch.setattr(settings(), "trading_calendar_year", 2026)
    monkeypatch.setattr(settings(), "trading_holidays", "")
    point = dict(
        value=25000,
        change_pct=2,
        as_of="2026-11-30T16:00:00+05:30",
        source=URL,
        trading_date="2026-11-30",
        verified=True,
        context="previous_close",
        label="Nifty",
    )
    values = {k: None for k in Inputs.model_fields}
    values.update(
        nifty=point,
        global_cue={**point, "label": "Nasdaq"},
        best_sector={**point, "label": "IT"},
        worst_sector={**point, "label": "PSU Bank", "change_pct": -2},
    )
    return render(Inputs.model_validate(values), NOW, {URL})[1]


def test_three_parts_are_bounded_and_require_evidence(evidence):
    parts = render_thread(evidence, NOW)
    assert len(parts) == 3
    assert all(service.weighted_length(p) <= 280 for p in parts)
    assert "Previous close" in parts[0] and "Nasdaq" in parts[1] and "PSU Bank" in parts[2]
    evidence["data"].pop("global_cue")
    with pytest.raises(x_api.XError, match="INSUFFICIENT_EVIDENCE"):
        render_thread(evidence, NOW)


@pytest.fixture
async def root(db, evidence, monkeypatch):
    c = settings()
    monkeypatch.setattr(c, "x_enabled", True)
    monkeypatch.setattr(c, "x_monthly_post_limit", 20)
    monkeypatch.setattr(c, "x_daily_attempt_limit", 1)
    account = await service.account(db)
    account.tokens, account.user_id = "test-only", "123"
    account.schedules = {"MARKET_DAILY": {"enabled": True, "time": "08:30"}}
    row = m.XPost(
        kind="MARKET_DAILY",
        trading_date=NOW.date(),
        dedupe_key="test-thread",
        status="APPROVED",
        content="",
        evidence={},
        approved_at=NOW,
    )
    db.add(row)
    await service.assign_content(db, row, "initial", evidence)
    await db.commit()
    monkeypatch.setattr(x_api, "access_token", AsyncMock(return_value="mock"))
    monkeypatch.setattr(x_api, "identity", AsyncMock(return_value={"id": "123"}))
    return row


async def test_sequential_replies_are_durable_and_not_duplicated(db, root, monkeypatch):
    send = AsyncMock(side_effect=[{"data": {"id": str(i)}} for i in (101, 102, 103)])
    monkeypatch.setattr(x_api, "request", send)
    await service.publish(db, root.id)
    second = await db.scalar(select(m.XPost).where(m.XPost.status == "QUEUED"))
    assert second.evidence["thread_parent"] == root.id
    await service.publish(db, second.id)
    third = await db.scalar(select(m.XPost).where(m.XPost.status == "QUEUED"))
    await service.publish(db, third.id)
    bodies = [call.kwargs["json"] for call in send.await_args_list]
    assert "reply" not in bodies[0]
    assert bodies[1]["reply"]["in_reply_to_tweet_id"] == "101"
    assert bodies[2]["reply"]["in_reply_to_tweet_id"] == "102"
    assert third.evidence["thread_index"] == 2
    assert not await db.scalar(select(m.XPost.id).where(m.XPost.status == "QUEUED"))
    with pytest.raises(x_api.XError):
        await service.publish(db, root.id)
    assert send.await_count == 3


@pytest.mark.parametrize("status,expected", [(403, "FAILED"), (None, "UNCERTAIN")])
async def test_failed_or_uncertain_parent_never_queues_reply(
    db, root, monkeypatch, status, expected
):
    monkeypatch.setattr(
        x_api, "request", AsyncMock(side_effect=x_api.XError("TEST_FAILURE", status))
    )
    await service.publish(db, root.id)
    assert root.status == expected
    assert not await db.scalar(select(m.XPost.id).where(m.XPost.status == "QUEUED"))


async def test_budget_checked_for_whole_thread_before_first_send(db, root, monkeypatch):
    monkeypatch.setattr(settings(), "x_monthly_post_limit", 2)
    send = AsyncMock()
    monkeypatch.setattr(x_api, "request", send)
    with pytest.raises(x_api.XError, match="MONTHLY_ATTEMPT_LIMIT"):
        await service.publish(db, root.id)
    send.assert_not_awaited()


async def test_pause_between_parts_holds_next_reply(db, root, monkeypatch):
    send = AsyncMock(return_value={"data": {"id": "101"}})
    monkeypatch.setattr(x_api, "request", send)
    await service.publish(db, root.id)
    second = await db.scalar(select(m.XPost).where(m.XPost.status == "QUEUED"))
    account = await service.account(db)
    account.schedules = {"MARKET_DAILY": {"enabled": True, "paused": True, "time": "08:30"}}
    await db.commit()
    with pytest.raises(x_api.XError, match="X_TAB_PAUSED"):
        await service.publish(db, second.id)
    assert send.await_count == 1 and second.status == "QUEUED"


async def test_saved_monthly_limit_and_reset(db, root):
    a = await service.account(db)
    a.schedules = {**(a.schedules or {}), "monthly_limit": 2}
    root.attempts = 1
    db.add(m.XPost(kind="MANUAL", trading_date=NOW.date(), attempts=2, status="FAILED"))
    await db.commit()
    budget = await service.monthly_usage(db, a, NOW.date())
    assert budget["usage"] == {
        "used": 3,
        "remaining": 0,
        "reset": "2027-01-01",
        "categories": {root.kind: 1, "MANUAL": 2},
    }
    assert (await service.monthly_usage(db, a, NOW.date().replace(year=2027, month=1)))[
        "usage"
    ]["remaining"] == 2
