"""Synthetic market fixtures; no paid research or X requests."""

import json
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from packages.database import models as m
from packages.providers.x_api import XError
from packages.shared import x_publishing as service
from packages.shared.config import settings
from packages.shared.market_brief import IST, Inputs, render, rerender

URL = "https://www.nseindia.in/market-data"
NOW = datetime(2026, 12, 1, 8, 25, tzinfo=IST)


@pytest.fixture(autouse=True)
def calendar(monkeypatch):
    monkeypatch.setattr(settings(), "trading_calendar_year", 2026)
    monkeypatch.setattr(settings(), "trading_holidays", "2026-11-24")


def point(**changes):
    return dict(
        value="26151",
        change_pct="2.12",
        as_of="2026-11-30T15:30:00+05:30",
        source=URL,
        trading_date="2026-11-30",
        verified=True,
        context="previous_close",
        label="Nifty",
        **changes,
    )


def inputs(**changes):
    values = {key: None for key in Inputs.model_fields}
    values["nifty"] = point()
    values.update(changes)
    return Inputs.model_validate(values)


@pytest.mark.parametrize(
    "hour,minute,phase,label,ctx",
    [
        (8, 25, "PRE_MARKET", "Pre-Market", "previous_close"),
        (10, 0, "LIVE_MARKET", "Market Update", "live"),
        (16, 0, "POST_MARKET", "Market Close", "close"),
    ],
)
def test_sessions(hour, minute, phase, label, ctx):
    now = NOW.replace(hour=hour, minute=minute)
    p = point()
    if ctx != "previous_close":
        p.update(context=ctx, trading_date="2026-12-01", as_of=now.isoformat())
    text, e = render(inputs(nifty=p), now, {URL})
    assert text.startswith("📊 " + label + " | 1 Dec 2026")
    assert ("Previous close:" in text) == (ctx == "previous_close")
    assert e["session"] == phase and e["character_count"] == service.weighted_length(text) <= 280
    assert "Outlook:" in text and "Sensex" not in text and "GIFT" not in text


@pytest.mark.parametrize(
    "move,word", [("2.12", "positive"), ("-4.50", "risk-off"), ("0", "direction")]
)
def test_takeaway(move, word):
    p = point()
    p["change_pct"] = move
    text, _ = render(inputs(nifty=p), NOW, {URL})
    assert word in text.lower()


@pytest.mark.parametrize(
    "changes",
    [
        {"as_of": "2026-11-27T15:30:00+05:30", "trading_date": "2026-11-27"},
        {"as_of": "2026-12-01T15:30:00+05:30"},
        {"trading_date": "2026-11-29"},
        {"verified": False},
        {"source": "https://evil.example/data"},
    ],
)
def test_stale_conflicting_unverified_core_is_not_published(changes):
    p = point()
    p.update(changes)
    text, e = render(inputs(nifty=p), NOW, {URL})
    assert text == "SKIP_POST" and e["data_warnings"]


def test_missing_or_stale_optional_data_omitted():
    bad = point()
    bad["trading_date"] = "2026-11-29"
    text, e = render(inputs(sensex=bad, gift_nifty=None), NOW, {URL})
    assert "Sensex" not in text and "GIFT" not in text
    assert any("sensex" in warning for warning in e["data_warnings"])


def test_long_brief_shortens_whole_lines_in_order():
    # Synthetic maximum-width figures exercise line removal, not real market claims.
    nifty = {**point(), "value": "1000000", "change_pct": "100"}
    sensex = {**nifty, "label": "Sensex"}
    macro = {**point(), "value": "1000000", "label": "GDP Q2", "context": "release"}
    best = {**point(), "label": "Financial Services", "change_pct": "100"}
    worst = {**point(), "label": "Consumer Durables", "change_pct": "-100"}
    cue = {**point(), "label": "Hang Seng", "change_pct": "-100"}
    text, e = render(
        inputs(
            nifty=nifty,
            sensex=sensex,
            macro=macro,
            best_sector=best,
            worst_sector=worst,
            global_cue=cue,
        ),
        NOW,
        {URL},
    )
    assert service.weighted_length(text) <= 280
    assert "Nifty" in text and "Outlook:" in text
    assert "worst_sector: omitted to fit" in e["data_warnings"]
    assert text.splitlines()[-1].startswith(("#StockMarket", "https://"))


def test_weekend_and_holiday():
    assert render(inputs(), NOW.replace(day=5), {URL})[0] == "SKIP_POST"
    now = NOW.replace(month=11, day=24)
    cue = {
        **point(),
        "label": "Dow",
        "context": "close",
        "as_of": "2026-11-23T22:00:00+05:30",
        "trading_date": "2026-11-23",
    }
    text, e = render(inputs(global_cue=cue), now, {URL})
    assert "Markets Closed | 24 Nov 2026" in text and "NSE/BSE closed" in text
    assert "Previous close" not in text and e["validation_status"] == "VALID"


def test_session_change_invalidates_saved_data():
    _, e = render(inputs(), NOW, {URL})
    assert rerender(e, NOW.replace(hour=10))[0] == "SKIP_POST"


async def test_openai_failure_uses_only_valid_retained_inputs(db, monkeypatch):
    from packages.providers import market_research

    _, e = render(inputs(), NOW, {URL})
    db.add(
        m.XPost(
            trading_date=NOW.date(),
            kind="MARKET_TEST",
            dedupe_key="fallback-fixture",
            content="old",
            status="DRAFT",
            evidence=e,
        )
    )
    await db.commit()
    monkeypatch.setattr(
        market_research, "generate", AsyncMock(side_effect=XError("OPENAI_HTTP_503"))
    )
    text, e = await service.generate_market_brief(db, NOW)
    assert text != "SKIP_POST" and e["model"] == "deterministic fallback"
    with pytest.raises(XError, match="OPENAI_HTTP_503"):
        await service.generate_market_brief(db, NOW.replace(hour=10))


def test_structured_response_ignores_model_count_and_unverified_prose():
    from packages.providers.market_research import validate_result

    value = {
        "data": inputs().model_dump(mode="json"),
        "tweet": "Guaranteed returns!",
        "market_bias": "POSITIVE",
        "character_count": 1,
        "data_warnings": [],
    }
    payload = {
        "status": "completed",
        "output": [
            {"type": "web_search_call", "action": {"sources": [{"url": URL}]}},
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(value)}]},
        ],
    }
    text, e = validate_result(payload, NOW)
    assert "Guaranteed" not in text and e["character_count"] == service.weighted_length(text) > 1


async def test_regenerate_requires_new_approval_and_blocks_queued_posts(
    admin_client, db, monkeypatch
):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lock():
        yield

    monkeypatch.setattr(service, "operation_lock", lock)
    monkeypatch.setattr(m, "now", lambda: NOW)
    text, e = render(inputs(), NOW, {URL})
    row = m.XPost(
        trading_date=NOW.date(),
        kind="MARKET_TEST",
        dedupe_key="regenerate-fixture",
        content=text,
        status="APPROVED",
        approved_at=NOW,
        evidence=e,
    )
    db.add(row)
    await db.commit()
    response = await admin_client.post("/api/v1/admin/x/" + row.id + "/regenerate")
    assert response.status_code == 200, response.text
    await db.refresh(row)
    assert row.status == "DRAFT" and row.approved_at is None
    row.status = "QUEUED"
    await db.commit()
    assert (await admin_client.post("/api/v1/admin/x/" + row.id + "/regenerate")).status_code == 409


def test_conflicting_global_signal_is_cautious():
    cue = {**point(), "label": "Nasdaq", "change_pct": "-4"}
    text, e = render(inputs(global_cue=cue), NOW, {URL})
    assert e["market_bias"] == "NEUTRAL" and "Mixed cues" in text
