"""Synthetic morning briefing, scheduler and analytics checks. No live sends."""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from packages.database import models as m
from packages.providers import x_api
from packages.shared import x_publishing as service
from packages.shared.config import settings
from packages.shared.market_brief import IST, Inputs, render
from packages.shared.morning_brief import BRAND, URL, build, validate_edits
from packages.shared.x_metrics import collect, extract, summary

NOW = datetime(2026, 12, 8, 8, 20, tzinfo=IST)
SOURCE = "https://www.nseindia.in/market-data"


@pytest.fixture
def evidence(monkeypatch):
    monkeypatch.setattr(m, "now", lambda: NOW)
    monkeypatch.setattr(settings(), "trading_calendar_year", 2026)
    monkeypatch.setattr(settings(), "trading_holidays", "")
    p = dict(
        value=25000,
        change_pct=2,
        as_of="2026-12-07T16:00:00+05:30",
        source=SOURCE,
        trading_date="2026-12-07",
        verified=True,
        context="previous_close",
        label="Nifty",
    )
    values = {key: None for key in Inputs.model_fields}
    values.update(
        nifty=p,
        sensex={**p, "label": "Sensex", "value": 83000},
        global_cue={**p, "label": "Nasdaq"},
        best_sector={**p, "label": "IT"},
        worst_sector={**p, "label": "PSU Bank", "change_pct": -2},
    )
    _, result = render(Inputs.model_validate(values), NOW, {SOURCE})
    return {
        **result,
        "morning_format": "morning-v1",
        "intelligence": {
            "events": [
                {
                    "code": "RBI_POLICY",
                    "occurs_at": "2026-12-08T10:00:00+05:30",
                    "observed_at": NOW.isoformat(),
                    "source": SOURCE,
                    "verified": True,
                }
            ]
        },
    }


def test_four_branded_cards_and_three_card_fallback(evidence):
    parts, report = build(evidence, NOW)
    assert len(parts) == 4 and report["publication_status"] == "READY"
    assert all(BRAND in text and "8 Dec 2026" in text for text in parts)
    assert all(service.weighted_length(text) <= 280 for text in parts)
    assert all(URL not in text for text in parts[:-1]) and parts[-1].endswith(URL)
    assert "Nifty 25,000" in parts[0] and "Sensex 83,000" in parts[0]
    assert "RBI policy" in parts[3]
    evidence["intelligence"] = {}
    parts, _ = build(evidence, NOW)
    assert len(parts) == 3 and "3/3" in parts[-1] and parts[-1].endswith(URL)


def test_missing_stale_and_company_edits_block(evidence):
    parts, _ = build(evidence, NOW)
    altered = parts.copy()
    altered[0] = altered[0].replace("Nifty", "Reliance")
    with pytest.raises(x_api.XError):
        validate_edits(parts, altered)
    altered = parts.copy()
    altered[0] = altered[0].replace("25,000", "26,000")
    with pytest.raises(x_api.XError):
        validate_edits(parts, altered)
    evidence["data"].pop("global_cue")
    with pytest.raises(x_api.XError, match="GLOBAL_OR_SECTORS"):
        build(evidence, NOW)
    evidence["data"]["nifty"]["trading_date"] = "2026-12-04"
    with pytest.raises(x_api.XError, match="CORE_DATA"):
        build(evidence, NOW)


async def test_three_scheduler_stages_and_one_research_request(db, evidence, monkeypatch):
    account = await service.account(db)
    account.auto_publish = True
    account.schedules = {"MARKET_DAILY": {"enabled": True, "auto_publish": True, "time": "08:30"}}
    await db.commit()
    research = AsyncMock(return_value=("initial", evidence))
    monkeypatch.setattr(service, "generate_market_brief", research)
    monkeypatch.setattr(m, "now", lambda: NOW + timedelta(minutes=5))
    first = (await service.generate_scheduled(db, "MARKET_DAILY"))[0]
    assert first.status == "RESEARCHED"
    assert not await service.generate_scheduled(db, "MARKET_DAILY")
    monkeypatch.setattr(m, "now", lambda: NOW + timedelta(minutes=10))
    assert (await service.generate_scheduled(db, "MARKET_DAILY"))[0].status == "DRAFT"
    assert len(first.evidence["thread_parts"]) == 1
    assert not await service.generate_scheduled(db, "MARKET_DAILY")
    monkeypatch.setattr(m, "now", lambda: NOW + timedelta(minutes=15))
    assert (await service.generate_scheduled(db, "MARKET_DAILY"))[0].status == "QUEUED"
    assert not await service.generate_scheduled(db, "MARKET_DAILY")
    research.assert_awaited_once()


@pytest.mark.parametrize("day", [datetime(2026, 12, 6, 8, 20, tzinfo=IST), NOW])
async def test_weekends_and_configured_holidays_skip(db, evidence, monkeypatch, day):
    account = await service.account(db)
    account.schedules = {"MARKET_DAILY": {"enabled": True, "time": "08:30"}}
    await db.commit()
    monkeypatch.setattr(m, "now", lambda: day)
    monkeypatch.setattr(settings(), "trading_holidays", "2026-12-08")
    research = AsyncMock()
    monkeypatch.setattr(service, "generate_market_brief", research)
    assert not await service.generate_scheduled(db, "MARKET_DAILY")
    research.assert_not_awaited()


def test_metrics_unavailable_not_zero():
    assert extract({})["engagement_rate"] is None
    values = extract(
        {
            "public_metrics": {"impression_count": 100, "bookmark_count": 0},
            "non_public_metrics": {"engagements": 5, "user_profile_clicks": 2},
        }
    )
    assert values["engagement_rate"] == 5 and values["bookmarks"] == 0
    assert values["profile_clicks"] == 2 and values["profile_visits"] is None


async def test_one_regeneration_for_invalid_output_not_http_errors(db, evidence, monkeypatch):
    row = m.XPost(
        kind="MARKET_TEST", trading_date=NOW.date(), status="GENERATING", content="", evidence={}
    )
    db.add(row)
    await db.commit()
    request = AsyncMock(side_effect=[x_api.XError("AI_RESEARCH_INVALID"), ("valid", evidence)])
    monkeypatch.setattr(service, "generate_market_brief", request)
    _, result = await service.research_with_regeneration(db, row, NOW)
    assert result["research_attempts"] == 2 and request.await_count == 2
    request = AsyncMock(side_effect=x_api.XError("OPENAI_HTTP_400", 400))
    monkeypatch.setattr(service, "generate_market_brief", request)
    with pytest.raises(x_api.XError, match="OPENAI_HTTP_400"):
        await service.research_with_regeneration(db, row, NOW)
    request.assert_awaited_once()


async def test_metrics_fallback_and_no_duplicate_paid_reads(db, evidence, monkeypatch):
    account = await service.account(db)
    account.tokens = "test"
    account.user_id = "123"
    root = m.XPost(
        kind="MARKET_DAILY",
        trading_date=NOW.date(),
        content="root",
        evidence=evidence,
        status="PUBLISHED",
        post_id="456",
    )
    db.add(root)
    await db.commit()
    monkeypatch.setattr(x_api, "access_token", AsyncMock(return_value="test"))
    request = AsyncMock(
        side_effect=[
            x_api.XError("X_HTTP_403", 403),
            {
                "data": [
                    {"id": "456", "public_metrics": {"impression_count": 100, "bookmark_count": 3}}
                ]
            },
            {"data": {"public_metrics": {"followers_count": 50}}},
        ]
    )
    monkeypatch.setattr(x_api, "request", request)
    assert (await collect(db))["status"] == "COLLECTED"
    assert (await collect(db))["status"] == "ALREADY_COLLECTED"
    assert request.await_count == 3
    snapshot = await db.scalar(select(m.XMetricSnapshot))
    assert snapshot.metrics["impressions"] == 100 and snapshot.metrics["engagement_rate"] is None


async def test_evaluation_only_after_thirty_complete_sessions(db, evidence):
    day = NOW.date()
    for i in range(30):
        while day.weekday() >= 5:
            day -= timedelta(days=1)
        root = m.XPost(
            kind="MARKET_DAILY",
            trading_date=day,
            content="root",
            status="PUBLISHED",
            evidence={**evidence, "thread_parts": ["a", "b", "c"], "thread_index": 0},
        )
        db.add(root)
        await db.flush()
        for part in (1, 2):
            db.add(
                m.XPost(
                    kind="MARKET_DAILY",
                    trading_date=day,
                    content="reply",
                    status="PUBLISHED" if i < 29 else "FAILED",
                    evidence={
                        "thread_root": root.id,
                        "thread_parent": root.id,
                        "thread_index": part,
                    },
                )
            )
        day -= timedelta(days=1)
    await db.commit()
    assert (await summary(db))["completed_sessions"] == 29
    failed = (await db.scalars(select(m.XPost).where(m.XPost.status == "FAILED"))).all()
    for row in failed:
        row.status = "PUBLISHED"
    await db.commit()
    assert (await summary(db))["evaluation_status"] == "READY_FOR_REVIEW"


async def test_four_part_resume_keeps_original_root(db, admin_client, evidence, monkeypatch):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lock():
        yield

    monkeypatch.setattr(service, "operation_lock", lock)
    monkeypatch.setattr(settings(), "x_enabled", True)
    monkeypatch.setattr(settings(), "x_monthly_post_limit", 20)
    monkeypatch.setattr(settings(), "x_daily_attempt_limit", 1)
    a = await service.account(db)
    a.tokens, a.user_id = "test", "123"
    a.schedules = {"MARKET_DAILY": {"enabled": True, "time": "08:30"}}
    root = m.XPost(
        kind="MARKET_DAILY",
        trading_date=NOW.date(),
        status="APPROVED",
        content="",
        evidence={},
        approved_at=NOW,
    )
    db.add(root)
    await service.assign_content(db, root, "initial", evidence)
    await db.commit()
    monkeypatch.setattr(x_api, "access_token", AsyncMock(return_value="mock"))
    monkeypatch.setattr(x_api, "identity", AsyncMock(return_value={"id": "123"}))
    send = AsyncMock(
        side_effect=[
            {"data": {"id": "101"}},
            {"data": {"id": "102"}},
            x_api.XError("X_HTTP_429", 429),
            {"data": {"id": "103"}},
            {"data": {"id": "104"}},
        ]
    )
    monkeypatch.setattr(x_api, "request", send)
    await service.publish(db, root.id)
    for _ in range(2):
        next_row = await db.scalar(select(m.XPost).where(m.XPost.status == "QUEUED"))
        await service.publish(db, next_row.id)
    assert next_row.status == "FAILED" and root.evidence["thread_publication_status"] == "PARTIAL"
    assert not await db.scalar(select(m.XPost.id).where(m.XPost.status == "QUEUED"))
    response = await admin_client.post(f"/api/v1/admin/x/{next_row.id}/thread-resume")
    assert response.status_code == 200
    await service.publish(db, next_row.id)
    fourth = await db.scalar(select(m.XPost).where(m.XPost.status == "QUEUED"))
    assert not fourth.evidence["recovery_authorized"]
    await service.publish(db, fourth.id)
    assert root.post_id == "101" and root.evidence["thread_publication_status"] == "PUBLISHED"
    assert send.await_count == 5
    assert send.await_args_list[-1].kwargs["json"]["reply"]["in_reply_to_tweet_id"] == "103"
    assert (
        await admin_client.post(f"/api/v1/admin/x/{next_row.id}/thread-resume")
    ).status_code == 409


async def test_stage_configuration_order(admin_client, monkeypatch):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lock():
        yield

    monkeypatch.setattr(service, "operation_lock", lock)
    valid = {
        "kind": "MARKET_DAILY",
        "enabled": True,
        "time": "08:30",
        "research_time": "08:20",
        "validation_time": "08:25",
    }
    assert (await admin_client.post("/api/v1/admin/x/schedule", json=valid)).status_code == 200
    assert (
        await admin_client.post(
            "/api/v1/admin/x/schedule", json={**valid, "research_time": "08:40"}
        )
    ).status_code == 422
    assert (
        await admin_client.post("/api/v1/admin/x/schedule", json={**valid, "time": "09:30"})
    ).status_code == 422


def test_v2_four_posts_without_final_brand_or_link(evidence):
    evidence["morning_format"] = "morning-v2"
    parts, report = build(evidence, NOW)
    assert len(parts) == 4
    assert report["format_version"] == "morning-v2"
    assert parts[3].startswith("Market Outlook")
    assert "meraipo" not in parts[3].lower()
    assert all("https://" not in p and service.weighted_length(p) <= 280 for p in parts)
    evidence["intelligence"] = {}
    with pytest.raises(x_api.XError, match="OUTLOOK_INSUFFICIENT_DATA"):
        build(evidence, NOW)


def test_monday_us_close_and_repo_rate(evidence):
    monday = datetime(2026, 12, 7, 9, 5, tzinfo=IST)
    evidence["morning_format"] = "morning-v2"
    for point in evidence["data"].values():
        if isinstance(point, dict):
            point.update(trading_date="2026-12-04", as_of="2026-12-04T16:10:00+05:30")
    evidence["data"]["global_cue"].update(as_of="2026-12-04T16:00:00-05:00", change_pct=-2.37)
    evidence["intelligence"] = {
        "observations": [
            {
                "metric": "repo_rate",
                "value": 6,
                "change_pct": None,
                "as_of": "2026-12-04T10:05:00+05:30",
                "trading_date": "2026-12-04",
                "source": SOURCE,
                "verified": True,
                "context": "release",
                "label": "RBI repo rate",
            }
        ]
    }
    parts, _ = build(evidence, monday)
    assert "cautious" in parts[0]
    assert "Nasdaq" in parts[1]
    assert "RBI repo rate" in parts[3]
    evidence["data"]["global_cue"]["trading_date"] = "2026-12-03"
    evidence["data"]["global_cue"]["as_of"] = "2026-12-03T16:00:00-05:00"
    with pytest.raises(x_api.XError, match="GLOBAL_OR_SECTORS"):
        build(evidence, monday)


def test_v2_prompt_schema_and_empty_insufficient_response(evidence):
    import json

    from packages.providers.market_research import MARKET_PROMPT, research_schema, validate_result
    from packages.shared.market_brief import Brief, Inputs

    assert "repo_rate" in research_schema()["$defs"]["Observation"]["properties"]["metric"]["enum"]
    assert "four" in MARKET_PROMPT.lower()
    result = Brief(
        data=Inputs(**{key: None for key in Inputs.model_fields}),
        tweet="",
        market_bias="NEUTRAL",
        character_count=0,
        publication_status="INSUFFICIENT_DATA",
        report_date=NOW.date(),
        data_warnings=["Missing verified sector observations"],
    ).model_dump(mode="json")
    payload = {
        "status": "completed",
        "output": [
            {"type": "web_search_call", "action": {"sources": [{"url": SOURCE}]}},
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(result)}]},
        ],
    }
    text, review = validate_result(payload, NOW)
    assert text == "SKIP_POST"
    assert review["publication_status"] == "INSUFFICIENT_DATA" and review["tweets"] == []


@pytest.mark.parametrize("bad", ["brand", "url", "missing", "order", None])
def test_v2_ready_response_contract(evidence, bad):
    import json

    from packages.providers.market_research import validate_result

    categories = ["INDIA_MARKET", "GLOBAL_MARKET", "SECTOR_WATCH", "MARKET_OUTLOOK"]
    tweets = [
        {"sequence": i + 1, "category": category, "text": f"8 Dec 2026 {i + 1}/4 Verified preview"}
        for i, category in enumerate(categories)
    ]
    if bad == "brand":
        tweets[3]["text"] += " MeraIPO"
    elif bad == "url":
        tweets[3]["text"] += " https://www.meraipo.com/"
    elif bad == "missing":
        tweets.pop()
    elif bad == "order":
        tweets.reverse()
    data = {key: evidence["data"].get(key) for key in Inputs.model_fields}
    result = dict(
        data=data,
        intelligence=evidence["intelligence"],
        tweets=tweets,
        publication_status="READY",
        report_date=str(NOW.date()),
        tweet="",
        market_bias="NEUTRAL",
        character_count=0,
        data_warnings=[],
    )
    payload = {
        "status": "completed",
        "output": [
            {"type": "web_search_call", "action": {"sources": [{"url": SOURCE}]}},
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(result)}]},
        ],
    }
    if bad:
        with pytest.raises(x_api.XError, match="AI_RESEARCH_INVALID"):
            validate_result(payload, NOW)
    else:
        _, review = validate_result(payload, NOW)
        assert review["morning_format"] == "morning-v2"
        assert len(review["proposed_tweets"]) == 4


def test_single_post_four_sections_and_budget(evidence):
    evidence["morning_format"] = "morning-single-v1"
    parts, report = build(evidence, NOW)
    assert len(parts) == 1 and service.weighted_length(parts[0]) <= 280
    assert all(label in parts[0] for label in ["India:", "Global:", "Sectors:", "Outlook:"])
    assert parts[0].endswith("#Nifty #StockMarket")
    assert "1/4" not in parts[0] and "https://" not in parts[0]
    assert report["format_version"] == "morning-single-v1"
    assert len(report["tweets"]) == 1
    evidence["intelligence"] = {}
    with pytest.raises(x_api.XError, match="INSUFFICIENT_DATA"):
        build(evidence, NOW)


@pytest.mark.parametrize("format_name", ["morning-single-v1", "morning-premium-v1"])
async def test_single_market_publication_never_creates_reply(
    db, evidence, monkeypatch, format_name
):
    monkeypatch.setattr(settings(), "x_enabled", True)
    monkeypatch.setattr(settings(), "x_monthly_post_limit", 20)
    monkeypatch.setattr(settings(), "x_daily_attempt_limit", 1)
    account = await service.account(db)
    account.tokens, account.user_id = "test", "123"
    account.schedules = {"MARKET_DAILY": {"enabled": True, "time": "08:30"}}
    root = m.XPost(
        kind="MARKET_DAILY",
        trading_date=NOW.date(),
        status="APPROVED",
        content="",
        evidence={},
        approved_at=NOW,
    )
    db.add(root)
    evidence["morning_format"] = format_name
    await service.assign_content(db, root, "initial", evidence)
    await db.commit()
    monkeypatch.setattr(x_api, "access_token", AsyncMock(return_value="mock"))
    monkeypatch.setattr(x_api, "identity", AsyncMock(return_value={"id": "123"}))
    send = AsyncMock(return_value={"data": {"id": "101"}})
    monkeypatch.setattr(x_api, "request", send)
    await service.publish(db, root.id)
    assert root.status == "PUBLISHED"
    assert send.await_count == 1
    assert "reply" not in send.await_args.kwargs["json"]
    assert not await db.scalar(select(m.XPost.id).where(m.XPost.status == "QUEUED"))
    assert (await summary(db))["format_version"] == format_name


def test_premium_retains_all_four_sections(evidence):
    evidence["morning_format"] = "morning-premium-v1"
    parts, report = build(evidence, NOW)
    assert len(parts) == 1 and 280 < service.weighted_length(parts[0]) <= 25000
    for text in [
        "India Market Update",
        "Global Market Pulse",
        "India Sector Watch",
        "Market Outlook",
        "Nifty 25,000",
        "Sensex 83,000",
        "Nasdaq",
        "IT +2.00%",
        "PSU Bank -2.00%",
        "RBI policy",
    ]:
        assert text in parts[0]
    assert report["format_version"] == "morning-premium-v1"
    validate_edits(parts, parts, 25000)
    with pytest.raises(x_api.XError):
        validate_edits(parts, parts)


def test_premium_edit_input_accepts_one_post():
    from apps.api.x_routes import ThreadEditInput

    assert ThreadEditInput(parts=["Verified section\n" * 50]).parts


def test_premium_vix_and_flows(evidence):
    evidence["morning_format"] = "morning-premium-v1"
    base = evidence["data"]["nifty"]
    evidence["intelligence"]["observations"] = [
        {**base, "change_pct": None, "metric": key, "value": value}
        for key, value in (("vix", 15), ("fii", -120), ("bank_nifty", 64000))
    ]
    [text], _ = build(evidence, NOW)
    assert "Bank Nifty 64,000" in text
    assert "FII net selling" in text
    assert "Upper 2: 25,236" in text and "Lower 2: 24,764" in text
    assert text.endswith("#StockMarket #Nifty #MarketUpdate")
    evidence["intelligence"]["observations"][0]["trading_date"] = "2026-12-04"
    [text], _ = build(evidence, NOW)
    assert "NIFTY EXPECTED MOVEMENT" not in text


def test_premium_small_moves_trade_and_crude(evidence):
    evidence["morning_format"] = "morning-premium-v1"
    base = evidence["data"]["nifty"]
    evidence["data"]["best_sector"].update(label="Hospitals", change_pct=0.38)
    evidence["data"]["worst_sector"].update(label="IT", change_pct=-0.71)
    evidence["intelligence"]["observations"] = [
        {**base, "metric": "brent", "value": 87, "change_pct": 1},
        {**base, "metric": "vix_provisional", "value": 14.58, "change_pct": None},
        {
            **base,
            "metric": "india_eu_trade_deal",
            "value": 1,
            "context": "release",
            "change_pct": None,
        },
    ]
    [post], _ = build(evidence, NOW)
    assert "TRADE AGREEMENT VS RISING CRUDE" in post
    assert "Hospitals +0.38%" in post and "IT -0.71%" in post
    assert "provisional" in post and "87.00 (+1.00%)" in post
    evidence["intelligence"]["observations"][-1]["verified"] = False
    assert "TRADE AGREEMENT" not in build(evidence, NOW)[0][0]


async def test_x_length_rejection_is_classified_without_echo(monkeypatch):
    import httpx

    monkeypatch.setattr(
        httpx.AsyncClient,
        "request",
        AsyncMock(
            return_value=httpx.Response(403, json={"detail": "Post too long: private content"})
        ),
    )
    with pytest.raises(x_api.XError, match="^X_POST_LENGTH_REJECTED$"):
        await x_api.request("POST", "/2/tweets", json={"text": "offline"})
