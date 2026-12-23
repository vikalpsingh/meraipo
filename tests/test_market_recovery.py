"""Offline regression fixtures. No database, provider calls or publishing."""

import json
from datetime import datetime
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr

from packages.providers import market_research as research
from packages.providers.market_share import extract
from packages.providers.x_api import XError
from packages.shared.config import settings
from packages.shared.market_brief import IST, Inputs
from packages.shared.morning_brief import build
from packages.shared.x_publishing import generate_market_brief

SOURCE = "https://www.nseindia.in/market-data"


@pytest.fixture
def response(monkeypatch):
    monkeypatch.setattr(settings(), "trading_calendar_year", 2026)
    monkeypatch.setattr(settings(), "trading_holidays", "")

    def run(day, status="INSUFFICIENT_DATA", label="USD/INR", missing=False, stale=False):
        now = datetime(2026, 12, day, 8, 20, tzinfo=IST)
        previous = f"2026-12-{day - 1}"
        point = dict(
            value=25500,
            change_pct=-0.38,
            verified=True,
            context="previous_close",
            source=SOURCE,
            trading_date=previous,
            as_of=previous + "T16:15:00+05:30",
            label="Nifty",
        )
        data = dict.fromkeys(Inputs.model_fields)
        data["nifty"] = None if missing else point
        data["sensex"] = dict(point, label="Sensex", value=82831, verified=not stale)
        obj = dict(
            data=data,
            report_date=str(now.date()),
            publication_status=status,
            intelligence={"observations": [dict(point, label=label, metric="usd_inr", value=90)]},
            tweets=[],
            tweet="",
            market_bias="NEUTRAL",
            character_count=0,
            data_warnings=["Conflicting S&P 500 closes; no timestamped Asian quotes"],
        )
        payload = {
            "status": "completed",
            "output": [
                {"type": "web_search_call", "action": {"sources": [{"url": SOURCE}]}},
                {"type": "message", "content": [{"type": "output_text", "text": json.dumps(obj)}]},
            ],
        }
        return now, research.validate_result(payload, now)

    return run


@pytest.mark.parametrize(
    "label",
    [
        "USD/INR — rupees per US dollar, closing quote as reported",
        "USD/INR (INR per USD; close as reported at 15:42 IST)",
    ],
)
def test_dec18_observation_labels(response, label):
    now, (text, evidence) = response(18, label=label)
    assert text != "SKIP_POST"
    [post], _ = build(evidence, now)
    assert "Nifty" in post and "Sensex" in post and "Global" not in post and "USD" not in post
    assert response(18, label=label, missing=True)[1][0] == "SKIP_POST"


def test_dec17_declared_conflict_not_overridden(response):
    _, (text, evidence) = response(17, "VALIDATION_FAILED")
    assert text == "SKIP_POST" and "Conflicting" in evidence["reason"]


def test_dec23_cannot_skip_mandatory_checks(response):
    for change in ({"missing": True}, {"stale": True}):
        _, (text, evidence) = response(23, **change)
        assert text == "SKIP_POST" and evidence["validation_field"].startswith("data.")


def test_redacted_validation_error(response):
    with pytest.raises(XError) as caught:
        response(18, label="private" * 20)
    assert caught.value.review["validation_field"] == "intelligence.observations.0.label"
    assert "128" in caught.value.review["reason"] and "private" not in str(caught.value.review)


def test_share_date_and_section_boundary(response):
    now, _ = response(23)
    html = "<h2>MeraIPO — Single X Premium post</h2><p>MERAIPO MORNING MARKET BRIEF | 23 DEC 2026</p><p>Nifty and Sensex previous close figures for the Indian session are shown below.</p><h2>Other</h2>ignore"
    assert "ignore" not in extract(html, now.date())["text"]
    assert "text" not in extract(html.replace("23 DEC", "22 DEC"), now.date())


async def test_uncertain_transport_no_retry_or_saved_fallback(response, monkeypatch):
    now, _ = response(23)
    monkeypatch.setattr(settings(), "openai_api_key", SecretStr("offline"))
    send = AsyncMock(side_effect=httpx.ReadTimeout("private"))
    monkeypatch.setattr(httpx.AsyncClient, "post", send)
    with pytest.raises(XError, match="UNCERTAIN") as caught:
        await generate_market_brief(None, now)
    assert "ReadTimeout" in caught.value.review["reason"] and "private" not in str(
        caught.value.review
    )
    send.assert_awaited_once()


async def test_0835_share_recheck_never_requeues(response, monkeypatch):
    from types import SimpleNamespace

    from packages.providers import market_share
    from packages.shared import x_publishing as service

    now, _ = response(23)
    monkeypatch.setattr(service.m, "now", lambda: now.replace(minute=35))
    row = SimpleNamespace(
        status="PUBLISHED", attempts=1, evidence={"share_preview": {"status": "Missing"}}
    )
    account = SimpleNamespace(schedules={"MARKET_DAILY": {"enabled": True}}, auto_publish=False)
    monkeypatch.setattr(service, "account", AsyncMock(return_value=account))
    monkeypatch.setattr(service, "load_market_settings", AsyncMock(return_value=settings()))
    fetch = AsyncMock(return_value={"status": "Still unavailable"})
    monkeypatch.setattr(market_share, "preview", fetch)
    db = AsyncMock()
    db.scalar.return_value = row
    for _ in range(2):
        assert not await service.generate_scheduled(db, "MARKET_DAILY")
    fetch.assert_not_awaited()
    assert row.status == "PUBLISHED" and row.attempts == 1


@pytest.mark.parametrize("case", ["verified", "stale", "conflict", "missing"])
async def test_0835_one_daily_post(response, monkeypatch, case):
    from types import SimpleNamespace

    from packages.providers import market_share, x_api
    from packages.shared import x_publishing as service

    now, (_, evidence) = response(23)
    now = now.replace(minute=34)
    monkeypatch.setattr(service.m, "now", lambda: now)
    account = SimpleNamespace(
        tokens="offline",
        user_id="123",
        auto_publish=True,
        schedules={"MARKET_DAILY": {"time": "08:30", "enabled": True, "auto_publish": True}},
    )
    assert service.schedules(account)["MARKET_DAILY"]["time"] == "08:35"
    monkeypatch.setattr(service, "account", AsyncMock(return_value=account))
    monkeypatch.setattr(service, "load_market_settings", AsyncMock(return_value=settings()))
    monkeypatch.setattr(settings(), "x_enabled", True)
    monkeypatch.setattr(
        service, "monthly_usage", AsyncMock(return_value={"usage": {"remaining": 5}})
    )
    monkeypatch.setattr(x_api, "identity", AsyncMock(return_value={"id": "123"}))
    monkeypatch.setattr(x_api, "access_token", AsyncMock(return_value="offline"))
    send = AsyncMock(return_value={"data": {"id": "456"}})
    monkeypatch.setattr(x_api, "request", send)
    [canonical], _ = build(evidence, now)
    candidate = canonical.replace("Nifty ", "Nifty: ", 1)
    if case == "stale":
        candidate = candidate.replace("23 DEC", "22 DEC")
    if case == "conflict":
        candidate += "\\nGuaranteed gains"
    fetch = AsyncMock(return_value={} if case == "missing" else {"text": candidate})
    monkeypatch.setattr(market_share, "preview", fetch)
    row = SimpleNamespace(
        id="daily",
        kind="MARKET_DAILY",
        trading_date=now.date(),
        status="DRAFT",
        attempts=0,
        content=canonical,
        evidence=evidence,
        approved_at=None,
        image_png=None,
    )
    db = AsyncMock()
    db.scalar.side_effect = [row, row, None, row, row]
    db.get.return_value = row
    assert not await service.generate_scheduled(db, "MARKET_DAILY")
    fetch.assert_not_awaited()
    now = now.replace(minute=35)
    assert (await service.generate_scheduled(db, "MARKET_DAILY"))[0].status == "QUEUED"
    assert not await service.generate_scheduled(db, "MARKET_DAILY")
    await service.publish(db, row.id)
    assert row.status == "PUBLISHED"
    assert not await service.generate_scheduled(db, "MARKET_DAILY")
    fetch.assert_awaited_once()
    send.assert_awaited_once()
    assert send.await_args.kwargs["json"] == {
        "text": candidate if case == "verified" else canonical
    }
    db.add.assert_not_called()
