"""No live X calls: approval, PKCE, identity, budgets, dates, and failure semantics."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from packages.database import models as m
from packages.providers import x_api
from packages.shared import x_publishing as service
from packages.shared.config import settings
from packages.shared.market_config import decrypt_secret, encrypt_secret


def test_schedule_ist_window_and_disabled():
    now = datetime(2026, 11, 18, 8, 45, tzinfo=service.IST)
    assert service.due({"enabled": True, "time": "08:45"}, now)
    assert not service.due({"enabled": True, "time": "09:00"}, now)
    assert not service.due({"enabled": False, "time": "08:45"}, now)
    assert not service.due({"enabled": True, "time": "07:45"}, now)


def test_market_research_rejects_missing_sources_dates_and_length():
    import json

    from packages.providers.market_research import validate_result

    now = datetime(2026, 11, 18, 3, 15, tzinfo=timezone.utc)
    url = "https://www.nseindia.com/market-data"
    result = {
        "ready": True,
        "text": "Markets 18 Nov: prior close snapshot. #StockMarket",
        "facts": [{"claim": "Prior close", "as_of": "2026-11-17T10:00:00Z", "url": url}],
        "reason": "",
    }
    payload = {
        "status": "completed",
        "output": [
            {"type": "web_search_call", "action": {"sources": [{"url": url}]}},
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(result)}]},
        ],
    }
    text, evidence = validate_result(payload, now)
    assert url not in text and evidence["facts"][0]["url"] == url and evidence["review_required"]
    for bad in ("2026-11-01T10:00:00Z", "2026-11-19T10:00:00Z", "2026-11-17T10:00:00"):
        result["facts"][0]["as_of"] = bad
        payload["output"][1]["content"][0]["text"] = json.dumps(result)
        with pytest.raises(x_api.XError):
            validate_result(payload, now)
    result["facts"][0]["as_of"] = "2026-11-17T10:00:00Z"
    result["facts"][0]["url"] = "https://unapproved.example/fake"
    payload["output"][1]["content"][0]["text"] = json.dumps(result)
    with pytest.raises(x_api.XError):
        validate_result(payload, now)


async def test_opening_image_dedup_and_disabled_publish(db, draft_setup, monkeypatch):
    row, ipo, a = draft_setup
    a.schedules = {"IPO_OPENING": {"enabled": True, "time": "08:45"}}
    await db.commit()
    rows = await service.generate_scheduled(db, "IPO_OPENING")
    assert len(rows) == 1 and rows[0].status == "DRAFT"
    post = rows[0]
    assert post.image_png.startswith(b"\x89PNG")
    more = await service.generate_scheduled(db, "IPO_OPENING")
    assert all(candidate.id != post.id for candidate in more)
    from packages.shared.email_template import content

    mail = await content(
        db,
        ipo.id,
        "https://www.meraipo.com",
        "private-unsubscribe",
        opening=True,
        inline_attachment=True,
    )
    assert mail["chart_png"] == post.image_png
    assert b"private-unsubscribe" not in post.image_png
    post.status, post.approved_at = "APPROVED", m.now()
    a.schedules = {"IPO_OPENING": {"enabled": False, "time": "08:45"}}
    await db.commit()
    with pytest.raises(x_api.XError, match="POST_TYPE_DISABLED"):
        await service.publish(db, post.id)
    a.schedules = {"IPO_OPENING": {"enabled": True, "time": "08:45"}}
    await db.commit()
    request = AsyncMock(side_effect=[{"data": {"id": "888"}}, {"data": {"id": "999"}}])
    monkeypatch.setattr(x_api, "request", request)
    await service.publish(db, post.id)
    assert post.status == "PUBLISHED"
    assert request.call_args_list[1].kwargs["json"]["media"]["media_ids"] == ["888"]


async def test_research_reserved_once_and_never_auto_published(db, draft_setup, monkeypatch):
    from packages.providers import market_research

    _, _, a = draft_setup
    a.schedules = {"MARKET_DAILY": {"enabled": True, "time": "08:45"}}
    a.auto_publish = True
    await db.commit()
    research = AsyncMock(
        return_value=(
            "Markets: prior close.",
            {"facts": [{"claim": "Prior close"}], "generated_at": m.now().isoformat()},
        )
    )
    monkeypatch.setattr(market_research, "generate", research)
    rows = await service.generate_scheduled(db, "MARKET_DAILY")
    assert rows[0].status == "DRAFT"
    assert not await service.generate_scheduled(db, "MARKET_DAILY")
    assert research.await_count == 1
    rows[0].status = "QUEUED"
    await db.commit()
    with pytest.raises(x_api.XError, match="APPROVAL_REQUIRED"):
        await service.publish(db, rows[0].id)


async def test_schedule_admin_validation_and_market_auto_gate(admin_client, db, monkeypatch):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lock():
        yield

    monkeypatch.setattr(service, "operation_lock", lock)
    r = await admin_client.post(
        "/api/v1/admin/x/schedule", json={"kind": "IPO_OPENING", "enabled": True, "time": "25:00"}
    )
    assert r.status_code == 422
    r = await admin_client.post(
        "/api/v1/admin/x/schedule", json={"kind": "IPO_OPENING", "enabled": True, "time": "09:15"}
    )
    assert r.status_code == 200
    state = (await admin_client.get("/api/v1/admin/x")).json()
    assert state["schedules"]["IPO_OPENING"] == {
        "enabled": True,
        "time": "09:15",
        "paused": False,
        "auto_publish": True,
    }
    assert not state["schedules"]["MARKET_DAILY"]["enabled"]
    assert "tokens" not in state and "openai_api_key" not in state
    r = await admin_client.post("/api/v1/admin/x/market-auto", json={"enabled": True})
    assert r.status_code == 409


def test_x_schedule_migration_roundtrip():
    import importlib

    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    initial = importlib.import_module("packages.database.migrations.versions.20261117_x_publishing")
    migration = importlib.import_module(
        "packages.database.migrations.versions.20261118_x_schedules"
    )
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE admin_users (id VARCHAR(36) PRIMARY KEY)"))
        with Operations.context(MigrationContext.configure(conn)):
            initial.upgrade()
            migration.upgrade()
            assert {c["name"] for c in sa.inspect(conn).get_columns("x_posts")} >= {
                "kind",
                "dedupe_key",
                "image_png",
            }
            assert not any(
                c["column_names"] == ["trading_date"]
                for c in sa.inspect(conn).get_unique_constraints("x_posts")
            )
            migration.downgrade()
            assert any(
                c["column_names"] == ["trading_date"]
                for c in sa.inspect(conn).get_unique_constraints("x_posts")
            )
            initial.downgrade()
    engine.dispose()


def test_length_and_calendar():
    assert service.weighted_length("https://x.co") == 23
    assert service.weighted_length("₹") == 2
    config = SimpleNamespace(trading_calendar_year=2026, trading_holidays="2026-11-17")
    assert not service.trading_day(config, datetime(2026, 11, 17).date())
    assert not service.trading_day(config, datetime(2026, 11, 15).date())
    assert service.trading_day(config, datetime(2026, 11, 18).date())
    with pytest.raises(x_api.XError):
        service.trading_day(config, datetime(2027, 1, 1).date())


@pytest.fixture
async def draft_setup(db, monkeypatch):
    now = datetime(2026, 11, 17, 3, 15, tzinfo=timezone.utc)
    monkeypatch.setattr(m, "now", lambda: now)
    c = settings()
    for k, v in dict(
        x_enabled=True,
        trading_calendar_year=2026,
        trading_holidays="",
        x_daily_attempt_limit=1,
        x_monthly_post_limit=20,
    ).items():
        monkeypatch.setattr(c, k, v)
    ipo = await db.scalar(select(m.IPO))
    company = await db.get(m.Company, ipo.company_id)
    company.is_demo = False
    ipo.status = "OPEN"
    ipo.raw_status = None
    ipo.source_timestamp = now - timedelta(hours=1)
    dates = await db.scalar(select(m.IPODate).where(m.IPODate.ipo_id == ipo.id))
    dates.open_date = now.date()
    dates.close_date = now.date() + timedelta(days=2)
    guide = await db.scalar(select(m.ApplicantGuide).where(m.ApplicantGuide.ipo_id == ipo.id))
    guide.verification_status = "VERIFIED"
    guide.schedule_status = "CONFIRMED"
    guide.reviewed_on = now.date()
    guide.source_url = "https://www.nseindia.com/ipo"
    await db.commit()
    row = await service.generate(db)
    a = await service.account(db)
    a.user_id = "123"
    a.tokens = encrypt_secret("{}")
    await db.commit()
    monkeypatch.setattr(x_api, "access_token", AsyncMock(return_value="private"))
    monkeypatch.setattr(
        x_api, "identity", AsyncMock(return_value={"id": "123", "username": "MeraIPO"})
    )
    return row, ipo, a


async def test_approval_required_and_duplicate_publish(db, draft_setup, monkeypatch):
    row, ipo, a = draft_setup
    send = AsyncMock(return_value={"data": {"id": "987"}})
    monkeypatch.setattr(x_api, "request", send)
    assert row.status == "DRAFT" and service.weighted_length(row.content) <= 280
    with pytest.raises(x_api.XError, match="APPROVAL_REQUIRED"):
        await service.publish(db, row.id)
    assert not send.called
    row.status = "APPROVED"
    row.approved_at = m.now()
    await db.commit()
    await service.publish(db, row.id)
    assert row.status == "PUBLISHED" and row.post_id == "987"
    with pytest.raises(x_api.XError):
        await service.publish(db, row.id)
    assert send.await_count == 1


async def test_ambiguous_send_is_not_retried(db, draft_setup, monkeypatch):
    row, _, _ = draft_setup
    row.status = "APPROVED"
    row.approved_at = m.now()
    await db.commit()
    monkeypatch.setattr(
        x_api, "request", AsyncMock(side_effect=x_api.XError("NETWORK_OUTCOME_UNKNOWN"))
    )
    await service.publish(db, row.id)
    assert row.status == "UNCERTAIN" and row.attempts == 1
    with pytest.raises(x_api.XError):
        await service.publish(db, row.id)


async def test_stale_data_and_budget_block_before_api(db, draft_setup, monkeypatch):
    row, ipo, _ = draft_setup
    row.status = "APPROVED"
    row.approved_at = m.now()
    ipo.source_timestamp = m.now() - timedelta(days=10)
    await db.commit()
    with pytest.raises(x_api.XError, match="NO_FRESH"):
        await service.publish(db, row.id)
    ipo.source_timestamp = m.now()
    row.attempts = 1
    await db.commit()
    with pytest.raises(x_api.XError, match="DAILY_ATTEMPT_LIMIT"):
        await service.publish(db, row.id)


async def test_wrong_account_rejected(monkeypatch):
    monkeypatch.setattr(
        x_api, "request", AsyncMock(return_value={"data": {"id": "123", "username": "Wrong"}})
    )
    with pytest.raises(x_api.XError, match="WRONG_X_ACCOUNT"):
        await x_api.identity("secret")


async def test_refresh_persists_rotated_tokens(db, monkeypatch):
    a = await service.account(db)
    a.tokens = encrypt_secret('{"access_token":"old","refresh_token":"old-refresh"}')
    a.expires_at = m.now() - timedelta(minutes=1)
    await db.commit()
    monkeypatch.setattr(
        x_api,
        "exchange",
        AsyncMock(
            return_value={
                "access_token": "new",
                "refresh_token": "new-refresh",
                "scope": x_api.SCOPES,
                "expires_in": 7200,
            }
        ),
    )
    assert await x_api.access_token(db, a) == "new"
    assert "new-refresh" in decrypt_secret(a.tokens)
    assert "new-refresh" not in a.tokens


async def test_admin_only_and_csrf(client, admin_client):
    # admin_client fixture signs in the same client; remove cookie for public check.
    cookies = dict(client.cookies)
    client.cookies.clear()
    assert (await client.get("/api/v1/admin/x")).status_code == 401
    client.cookies.update(cookies)
    headers = dict(client.headers)
    client.headers.pop("x-csrf-token", None)
    assert (await client.post("/api/v1/admin/x/draft")).status_code == 403
    client.headers.update(headers)


async def test_pkce_bound_single_use_flow(db, monkeypatch):
    import base64
    import hashlib
    import json
    from urllib.parse import parse_qs, urlsplit

    from fastapi import HTTPException

    from apps.api import x_routes

    config = settings()
    monkeypatch.setattr(config, "x_enabled", True)
    monkeypatch.setattr(config, "x_client_id", "client")
    monkeypatch.setattr(config, "x_client_secret", SecretStr("client-secret"))
    monkeypatch.setattr(
        config, "config_encryption_key", SecretStr("test-config-encryption-key-at-least-32")
    )
    monkeypatch.setattr(config, "public_origin", "https://www.meraipo.com")
    monkeypatch.setattr(config, "x_redirect_uri", "https://www.meraipo.com/api/v1/admin/x/callback")
    store = {}

    async def put(key, value, **kwargs):
        store[key] = value

    async def take(key):
        return store.pop(key, None)

    monkeypatch.setattr(x_routes.client, "set", put)
    monkeypatch.setattr(x_routes.client, "getdel", take)
    auth = (SimpleNamespace(id=None), SimpleNamespace(id="session1"))
    result = await x_routes.connect(auth, db)
    params = parse_qs(urlsplit(result["url"]).query)
    assert params["code_challenge_method"] == ["S256"]
    flow = json.loads(decrypt_secret(store["x:oauth:session1"]))
    assert params["code_challenge"] == [
        base64.urlsafe_b64encode(hashlib.sha256(flow["verifier"].encode()).digest())
        .decode()
        .rstrip("=")
    ]
    assert flow["verifier"] not in result["url"]
    with pytest.raises(HTTPException):
        await x_routes.callback(state="wrong", code="private-code", error="", auth=auth, db=db)
    assert not store
    with pytest.raises(HTTPException):
        await x_routes.callback(
            state=flow["state"], code="private-code", error="", auth=auth, db=db
        )


async def test_auto_requires_success(db, monkeypatch):
    from contextlib import asynccontextmanager

    from fastapi import HTTPException

    @asynccontextmanager
    async def unlocked():
        yield

    monkeypatch.setattr(service, "operation_lock", unlocked)
    from apps.api.x_routes import AutoInput, auto

    with pytest.raises(HTTPException):
        await auto(AutoInput(enabled=True), (SimpleNamespace(id=None),), db)


def test_blocked_market_retains_review_only_explanation():
    import json

    from packages.providers.market_research import validate_result

    payload = {
        "status": "completed",
        "output": [
            {
                "type": "message",
                "content": [
                    {
                        "type": "output_text",
                        "text": json.dumps(
                            {
                                "ready": False,
                                "text": "Unverified candidate",
                                "facts": [],
                                "reason": "No dated exchange evidence",
                            }
                        ),
                    }
                ],
            }
        ],
    }
    text, evidence = validate_result(payload, datetime.now(timezone.utc))
    assert text == "SKIP_POST"
    assert evidence["reason"] == "No dated exchange evidence"
    assert evidence["review_only"] is True


async def test_review_includes_ipo_with_unverified_guide(db, draft_setup):
    from apps.api.x_routes import GenerateInput, review_sources

    row, ipo, account = draft_setup
    guide = await db.scalar(select(m.ApplicantGuide).where(m.ApplicantGuide.ipo_id == ipo.id))
    guide.verification_status = "UNVERIFIED"
    await db.commit()
    result = await review_sources(GenerateInput(kind="IPO_OPENING"), auth=None, db=db)
    assert result["review"]["items"]
    assert "Guide verified" not in result["review"]["items"][0]["checks"]
    assert result["review"]["items"][0]["checks"]["Public feed source"] is True


async def test_manual_generation_requires_review_even_with_auto(db, draft_setup):
    row, ipo, account = draft_setup
    account.auto_publish = True
    account.schedules = {"IPO_OPENING": {"enabled": True, "time": "08:45"}}
    await db.commit()
    rows = await service.generate_scheduled(db, "IPO_OPENING", manual=True)
    assert rows[0].status == "DRAFT"


async def test_manual_draft_dedup_validation_and_approval(admin_client, db, monkeypatch):
    from contextlib import asynccontextmanager

    from apps.api import x_routes

    @asynccontextmanager
    async def lock():
        yield

    monkeypatch.setattr(service, "operation_lock", lock)
    monkeypatch.setattr(x_routes, "configured", lambda: settings())
    for text in ("   ", "a" * 281):
        response = await admin_client.post("/api/v1/admin/x/manual-draft", json={"content": text})
        assert response.status_code == 422
    for _ in range(2):
        response = await admin_client.post(
            "/api/v1/admin/x/manual-draft", json={"content": "MeraIPO connection test."}
        )
        assert response.status_code == 200
    rows = (await db.scalars(select(m.XPost).where(m.XPost.kind == "MANUAL"))).all()
    assert len(rows) == 1
    row = rows[0]
    assert row.status == "DRAFT" and row.attempts == 0 and row.approved_at is None
    assert (await admin_client.post(f"/api/v1/admin/x/{row.id}/publish")).status_code == 409
    monkeypatch.setattr(
        service,
        "snapshot",
        AsyncMock(side_effect=AssertionError("manual text must not query IPO content")),
    )
    assert (await admin_client.post(f"/api/v1/admin/x/{row.id}/approve")).status_code == 200
    assert (await admin_client.post(f"/api/v1/admin/x/{row.id}/publish")).status_code == 200
    await db.refresh(row)
    assert row.status == "QUEUED"


async def test_public_feed_opening_closing_without_manual_guide(db, draft_setup):
    row, ipo, a = draft_setup
    guide = await db.scalar(select(m.ApplicantGuide).where(m.ApplicantGuide.ipo_id == ipo.id))
    await db.delete(guide)
    ipo.source_provider = "IPOALERTS"
    dates = await db.scalar(select(m.IPODate).where(m.IPODate.ipo_id == ipo.id))
    dates.close_date = dates.open_date
    a.auto_publish = True
    a.schedules = {
        kind: {"enabled": True, "time": "08:45"} for kind in ("IPO_OPENING", "IPO_CLOSING")
    }
    await db.commit()
    opening = (await service.generate_scheduled(db, "IPO_OPENING"))[0]
    closing = (await service.generate_scheduled(db, "IPO_CLOSING"))[0]
    assert opening.status == closing.status == "QUEUED"
    assert "opens today" in opening.content and "closes today" in closing.content
    assert opening.dedupe_key != closing.dedupe_key
    assert closing.image_png and opening.image_png != closing.image_png
    await service.validate_post(db, closing)
    assert not await service.generate_scheduled(db, "IPO_CLOSING")
    ipo.source_timestamp = m.now() - timedelta(days=3)
    await db.commit()
    with pytest.raises(x_api.XError, match="IPO_PUBLIC_SOURCE_NOT_READY"):
        await service.validate_post(db, closing)


async def test_ipo_blocked_feed_refresh_recovery(db, draft_setup):
    row, ipo, a = draft_setup
    a.auto_publish = True
    a.schedules = {"IPO_OPENING": {"enabled": True, "time": "08:45"}}
    ipo.source_timestamp = m.now() - timedelta(days=3)
    await db.commit()
    blocked = (await service.generate_scheduled(db, "IPO_OPENING"))[0]
    assert blocked.status == "BLOCKED"
    assert not await service.generate_scheduled(db, "IPO_OPENING")
    ipo.source_timestamp = m.now()
    await db.commit()
    recovered = (await service.generate_scheduled(db, "IPO_OPENING"))[0]
    assert recovered.id == blocked.id and recovered.status == "QUEUED"
    ipo.quality = "CONFLICT"
    await db.commit()
    with pytest.raises(x_api.XError, match="IPO_PUBLIC_SOURCE_NOT_READY"):
        await service.validate_post(db, recovered)


@pytest.mark.parametrize("kind", ["IPO_OPENING", "IPO_CLOSING"])
async def test_scheduled_ipo_reuses_review_draft_without_approval(
    db, draft_setup, monkeypatch, kind
):
    _, ipo, account = draft_setup
    dates = await db.scalar(select(m.IPODate).where(m.IPODate.ipo_id == ipo.id))
    dates.close_date = dates.open_date
    account.schedules = {kind: {"enabled": True, "time": "08:45", "auto_publish": True}}
    account.auto_publish = False
    await db.commit()
    draft = (await service.generate_scheduled(db, kind, manual=True))[0]
    assert draft.status == "DRAFT"
    assert not await service.generate_scheduled(db, kind)
    account.auto_publish = True
    await db.commit()
    queued = (await service.generate_scheduled(db, kind))[0]
    assert queued.id == draft.id and queued.status == "QUEUED"
    assert queued.approved_at is None
    send = AsyncMock(side_effect=[{"data": {"id": "888"}}, {"data": {"id": "999"}}])
    monkeypatch.setattr(x_api, "request", send)
    await service.publish(db, queued.id)
    assert queued.status == "PUBLISHED" and queued.approved_at is None
    assert not await service.generate_scheduled(db, kind)
    assert send.await_count == 2


async def test_openai_connection_control_and_cooldown(admin_client, monkeypatch):
    from apps.api import x_routes
    from packages.providers import market_research

    monkeypatch.setattr(settings(), "openai_api_key", SecretStr("test-private"))
    limiter = AsyncMock(side_effect=[True, False])
    monkeypatch.setattr(x_routes.client, "set", limiter)
    generate = AsyncMock(
        return_value={
            "text": "MeraIPO integration test, not a market update.",
            "model": "test-model",
            "elapsed_ms": 20,
        }
    )
    monkeypatch.setattr(market_research, "connection_test", generate)
    result = await admin_client.post("/api/v1/admin/x/openai-test")
    assert result.status_code == 200
    assert result.json()["openai_test"]["text"].startswith("MeraIPO")
    assert "test-private" not in result.text
    assert (await admin_client.post("/api/v1/admin/x/openai-test")).status_code == 429
    assert generate.await_count == 1
    assert limiter.call_args.kwargs == {"nx": True, "ex": 300}


async def test_openai_connection_provider_no_research(monkeypatch):
    import httpx

    from packages.providers import market_research

    monkeypatch.setattr(settings(), "openai_api_key", SecretStr("test-private"))
    response = httpx.Response(
        200,
        json={
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": "Integration test."}],
                }
            ],
        },
    )
    post = AsyncMock(return_value=response)

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    client = Client()
    client.post = post
    monkeypatch.setattr(market_research.httpx, "AsyncClient", lambda **kwargs: client)
    result = await market_research.connection_test()
    assert result["text"] == "Integration test."
    body = post.call_args.kwargs["json"]
    assert "tools" not in body and body["store"] is False
    post.return_value = httpx.Response(401)
    with pytest.raises(x_api.XError, match="OPENAI_HTTP_401"):
        await market_research.connection_test()


@pytest.mark.parametrize(
    "provider_code,expected",
    [
        ("insufficient_quota", "OPENAI_QUOTA_EXHAUSTED"),
        ("rate_limit_exceeded", "OPENAI_RATE_LIMITED"),
        ("unknown", "OPENAI_HTTP_429"),
    ],
)
def test_openai_429_classification(provider_code, expected):
    import httpx

    from packages.providers.market_research import response_error

    error = response_error(
        httpx.Response(
            429, json={"error": {"code": provider_code, "message": "private account data"}}
        )
    )
    assert error.code == expected and error.status == 429
    assert "private" not in str(error)


async def test_current_ipo_test_disabled_schedule_and_dedup(db, draft_setup):
    _, ipo, account = draft_setup
    dates = await db.scalar(select(m.IPODate).where(m.IPODate.ipo_id == ipo.id))
    dates.open_date = m.now().date() - timedelta(days=1)
    account.auto_publish = True
    account.schedules = {}
    await db.commit()
    row = await service.generate_test(db, "IPO_OPENING", ipo.id)
    assert row.status == "DRAFT" and row.kind == "IPO_TEST"
    assert "open for subscription" in row.content and "opens today" not in row.content
    assert row.image_png.startswith(b"\x89PNG")
    assert (await service.generate_test(db, "IPO_OPENING", ipo.id)).id == row.id
    await service.validate_post(db, row)
    row.status = "QUEUED"
    await db.commit()
    with pytest.raises(x_api.XError, match="APPROVAL_REQUIRED"):
        await service.publish(db, row.id)


async def test_market_test_has_separate_budget_and_never_autopublishes(
    db, draft_setup, monkeypatch
):
    from packages.providers import market_research

    _, _, account = draft_setup
    account.auto_publish = True
    await db.commit()
    research = AsyncMock(
        return_value=(
            "Prior close summary #StockMarket",
            {"facts": [{"claim": "Prior close"}], "generated_at": m.now().isoformat()},
        )
    )
    monkeypatch.setattr(market_research, "generate", research)
    row = await service.generate_test(db, "MARKET_DAILY")
    assert row.kind == "MARKET_TEST" and row.status == "DRAFT"
    assert (await service.generate_test(db, "MARKET_DAILY")).id == row.id
    assert research.await_count == 1
    await service.validate_post(db, row)


async def test_market_weekend_skip_without_api(monkeypatch):
    from packages.providers import market_research

    monkeypatch.setattr(settings(), "openai_api_key", SecretStr("test"))
    text, evidence = await market_research.generate(
        datetime(2026, 11, 21, 3, 0, tzinfo=timezone.utc)
    )
    assert text == "SKIP_POST" and evidence["reason"] == "Weekend"


async def test_market_holiday_and_closing_prompt_context(monkeypatch):
    import json

    import httpx

    from packages.providers import market_research

    config = settings()
    monkeypatch.setattr(config, "openai_api_key", SecretStr("test"))
    monkeypatch.setattr(config, "trading_calendar_year", 2026)
    monkeypatch.setattr(config, "trading_holidays", "2026-11-24")

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    client = Client()
    client.post = AsyncMock(return_value=httpx.Response(200, json={}))
    monkeypatch.setattr(market_research.httpx, "AsyncClient", lambda **kw: client)
    monkeypatch.setattr(market_research, "validate_result", lambda payload, now: ("SKIP_POST", {}))
    await market_research.generate(datetime(2026, 11, 24, 3, 15, tzinfo=timezone.utc))
    body = client.post.call_args.kwargs["json"]
    assert json.loads(body["input"])["session"] == "HOLIDAY" and "+05:30" in body["input"]
    assert "No individual company names, citations" in body["instructions"]
    await market_research.generate(datetime(2026, 11, 25, 10, 30, tzinfo=timezone.utc))
    assert json.loads(client.post.call_args.kwargs["json"]["input"])["session"] == "POST_MARKET"


@pytest.mark.parametrize(
    "text",
    [
        "Market #StockMarket https://example.com",
        "Market #StockMarket #Nifty",
        "Market update",
        "**Market** #StockMarket",
        "📊" * 140 + " #StockMarket",
    ],
)
def test_market_public_format_rejects_links_hashtags_markdown_and_length(text):
    import json

    from packages.providers.market_research import validate_result

    url = "https://www.nseindia.com/market-data"
    now = datetime(2026, 11, 25, 3, 15, tzinfo=timezone.utc)
    body = {
        "ready": True,
        "text": text,
        "reason": "",
        "facts": [{"claim": "Prior close", "as_of": "2026-11-23T10:00:00Z", "url": url}],
    }
    payload = {
        "status": "completed",
        "output": [
            {"type": "web_search_call", "action": {"sources": [{"url": url}]}},
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(body)}]},
        ],
    }
    with pytest.raises(x_api.XError):
        validate_result(payload, now)


async def test_content_test_api_selected_ipo_and_skip_not_publishable(
    admin_client, db, draft_setup, monkeypatch
):
    from contextlib import asynccontextmanager

    from apps.api import x_routes
    from packages.providers import market_research

    _, ipo, _ = draft_setup

    @asynccontextmanager
    async def lock():
        yield

    monkeypatch.setattr(service, "operation_lock", lock)
    monkeypatch.setattr(x_routes, "configured", lambda: settings())
    response = await admin_client.post(
        "/api/v1/admin/x/content-test", json={"kind": "IPO_OPENING", "ipo_id": ipo.id}
    )
    assert response.status_code == 200
    row = await db.get(m.XPost, response.json()["test_id"])
    assert row.kind == "IPO_TEST" and row.evidence["ipo_id"] == ipo.id
    monkeypatch.setattr(settings(), "openai_api_key", SecretStr("test"))
    monkeypatch.setattr(
        market_research,
        "generate",
        AsyncMock(return_value=("SKIP_POST", {"reason": "No reliable core data", "facts": []})),
    )
    response = await admin_client.post(
        "/api/v1/admin/x/content-test", json={"kind": "MARKET_DAILY"}
    )
    key = response.json()["test_id"]
    assert (await db.get(m.XPost, key)).status == "SKIPPED"
    assert (await admin_client.post(f"/api/v1/admin/x/{key}/approve")).status_code == 409
    assert (await admin_client.post(f"/api/v1/admin/x/{key}/publish")).status_code == 409


@pytest.mark.parametrize("prior_status", ["PUBLISHED", "UNCERTAIN", "SENDING"])
async def test_cross_flow_duplicate_content_not_sent(db, draft_setup, monkeypatch, prior_status):
    from packages.providers import market_research

    prior, _, _ = draft_setup
    prior.status = prior_status
    await db.commit()
    research = AsyncMock(
        return_value=(
            prior.content,
            {"facts": [{"claim": "prior"}], "generated_at": m.now().isoformat()},
        )
    )
    monkeypatch.setattr(market_research, "generate", research)
    row = await service.generate_test(db, "MARKET_DAILY")
    assert row.status == "BLOCKED"
    assert row.error_code == "DUPLICATE_CONTENT_REVIEW_EXISTING_POST"
    assert row.evidence["duplicate_post_id"] == prior.id
    assert row.attempts == 0


async def test_market_skip_repeats_on_another_day_without_hash_conflict(
    db, draft_setup, monkeypatch
):
    from packages.providers import market_research

    now = m.now()
    monkeypatch.setattr(
        market_research,
        "generate",
        AsyncMock(return_value=("SKIP_POST", {"reason": "No data", "facts": []})),
    )
    first = await service.generate_test(db, "MARKET_DAILY")
    monkeypatch.setattr(m, "now", lambda: now + timedelta(days=1))
    second = await service.generate_test(db, "MARKET_DAILY")
    assert first.id != second.id and first.status == second.status == "SKIPPED"
    assert first.content_hash is None and second.content_hash is None


async def test_successful_approved_market_test_unlocks_opt_in(
    admin_client, db, draft_setup, monkeypatch
):
    from contextlib import asynccontextmanager

    from apps.api import x_routes

    @asynccontextmanager
    async def lock():
        yield

    monkeypatch.setattr(service, "operation_lock", lock)
    monkeypatch.setattr(x_routes, "configured", lambda: settings())
    row, _, _ = draft_setup
    row.kind = "MARKET_TEST"
    row.status = "PUBLISHED"
    row.approved_at = m.now()
    await db.commit()
    response = await admin_client.post("/api/v1/admin/x/market-auto", json={"enabled": True})
    assert response.status_code == 200
    assert service.schedules(await service.account(db))["MARKET_DAILY"]["auto_publish"] is True


def result_example(now, **changes):
    from packages.providers.results_research import Result

    data = dict(
        company="Example Limited",
        symbol="EXAMPLE",
        declared_at=now,
        current_start="2026-07-01",
        current_end="2026-09-30",
        previous_start="2026-04-01",
        previous_end="2026-06-30",
        current_basis="consolidated",
        previous_basis="consolidated",
        unit="INR crore",
        sales_current="121",
        sales_previous="100",
        profit_current="25",
        profit_previous="20",
        sources=["https://www.bseindia.com/results/example.pdf"],
    )
    return Result(**{**data, **changes})


@pytest.mark.parametrize(
    "sales,profit,expected",
    [("121", "25", True), ("120", "25", False), ("121", "24", False), ("100", "20", False)],
)
def test_results_strict_growth_threshold(sales, profit, expected):
    from packages.providers.results_research import evaluate

    now = datetime(2026, 11, 17, 10, 0, tzinfo=timezone.utc)
    item = result_example(now, sales_current=sales, profit_current=profit)
    assert evaluate(item, now)[2] is expected


@pytest.mark.parametrize(
    "changes,code",
    [
        ({"profit_previous": "0"}, "RESULT_NON_POSITIVE_BASE"),
        ({"profit_previous": "-1"}, "RESULT_NON_POSITIVE_BASE"),
        ({"sales_current": "NaN"}, "RESULT_NON_POSITIVE_BASE"),
        ({"previous_basis": "standalone"}, "RESULT_BASIS_MISMATCH"),
        ({"current_start": "2026-04-01"}, "RESULT_QUARTERS_NOT_COMPARABLE"),
        ({"previous_end": "2026-05-31"}, "RESULT_QUARTERS_NOT_COMPARABLE"),
    ],
)
def test_results_reject_incomparable_or_invalid_values(changes, code):
    from packages.providers.results_research import evaluate

    now = datetime(2026, 11, 17, 10, 0, tzinfo=timezone.utc)
    with pytest.raises(x_api.XError, match=code):
        evaluate(result_example(now, **changes), now)


async def test_results_scan_queues_only_qualifying_today_and_deduplicates(
    db, draft_setup, monkeypatch
):
    from packages.providers import results_research as provider

    _, _, account = draft_setup
    account.auto_publish = True
    account.schedules = {"RESULTS_DAILY": {"enabled": True, "time": "08:45", "auto_publish": True}}
    await db.commit()
    research = AsyncMock(
        return_value=provider.Results(
            items=[
                result_example(m.now()),
                result_example(m.now(), company="Low Ltd", symbol="LOW", profit_current="24"),
            ],
            reason="",
        )
    )
    monkeypatch.setattr(provider, "research", research)
    rows = await service.generate_results(db)
    assert rows[0].status == "SCANNED"
    assert rows[1].status == "QUEUED" and rows[2].status == "SKIPPED"
    assert "Sales +21.00% QoQ | PAT +25.00% QoQ" in rows[1].content
    await service.validate_post(db, rows[1])
    assert (await service.generate_results(db))[0].id == rows[0].id
    assert research.await_count == 1
    account.schedules = {"RESULTS_DAILY": {"enabled": False}}
    await db.commit()
    with pytest.raises(x_api.XError, match="POST_TYPE_DISABLED"):
        await service.validate_post(db, rows[1])


async def test_named_results_test_always_needs_approval_and_matches_company(
    db, draft_setup, monkeypatch
):
    from packages.providers import results_research as provider

    _, _, account = draft_setup
    account.auto_publish = True
    await db.commit()
    monkeypatch.setattr(
        provider,
        "research",
        AsyncMock(return_value=provider.Results(items=[result_example(m.now())], reason="")),
    )
    rows = await service.generate_results(db, company="EXAMPLE", manual=True)
    assert rows[1].kind == "RESULTS_TEST" and rows[1].status == "DRAFT"
    await service.validate_post(db, rows[1])
    mismatch = await service.generate_results(db, company="Different Company", manual=True)
    assert len(mismatch) == 1 and mismatch[0].evidence["post_ids"] == []


def test_results_today_declaration_uses_ist_date():
    from packages.providers.results_research import evaluate

    now = datetime(2026, 11, 17, 20, 0, tzinfo=timezone.utc)
    yesterday = result_example(now - timedelta(hours=6))
    with pytest.raises(x_api.XError, match="RESULT_NOT_IN_DECLARATION_WINDOW"):
        evaluate(yesterday, now)
    assert evaluate(yesterday, now, today_only=False)[2]


async def test_results_provider_rejects_unretrieved_source(monkeypatch):
    import httpx

    from packages.providers import results_research as provider

    monkeypatch.setattr(settings(), "openai_api_key", SecretStr("test"))
    now = datetime(2026, 11, 17, 10, 0, tzinfo=timezone.utc)
    result = provider.Results(items=[result_example(now)], reason="")

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    client = Client()
    client.post = AsyncMock(
        return_value=httpx.Response(
            200,
            json={
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": result.model_dump_json()}],
                    }
                ],
            },
        )
    )
    monkeypatch.setattr(provider.httpx, "AsyncClient", lambda **kwargs: client)
    with pytest.raises(x_api.XError, match="RESULT_SOURCE_NOT_VERIFIED"):
        await provider.research(now)


async def test_results_admin_workflow_and_automation_gate(
    admin_client, db, draft_setup, monkeypatch
):
    from contextlib import asynccontextmanager

    from apps.api import x_routes
    from packages.providers import results_research as provider

    @asynccontextmanager
    async def lock():
        yield

    monkeypatch.setattr(service, "operation_lock", lock)
    monkeypatch.setattr(x_routes, "configured", lambda: settings())
    monkeypatch.setattr(
        provider,
        "research",
        AsyncMock(return_value=provider.Results(items=[result_example(m.now())], reason="")),
    )
    assert (
        await admin_client.post("/api/v1/admin/x/results-auto", json={"enabled": True})
    ).status_code == 409
    response = await admin_client.post("/api/v1/admin/x/results-test", json={"company": "EXAMPLE"})
    assert response.status_code == 200
    row = await db.scalar(select(m.XPost).where(m.XPost.kind == "RESULTS_TEST"))
    assert row.status == "DRAFT"
    assert (await admin_client.post(f"/api/v1/admin/x/{row.id}/approve")).status_code == 200
    assert (await admin_client.post(f"/api/v1/admin/x/{row.id}/publish")).status_code == 200
    await db.refresh(row)
    row.status = "PUBLISHED"
    await db.commit()
    assert (
        await admin_client.post("/api/v1/admin/x/results-auto", json={"enabled": True})
    ).status_code == 200
    state = service.schedules(await service.account(db))
    assert state["RESULTS_DAILY"]["auto_publish"] is True
    assert state["RESULTS_DAILY"]["enabled"] is False


async def test_results_company_tests_have_daily_cap(db, draft_setup, monkeypatch):
    for number in range(5):
        db.add(
            m.XPost(
                kind="RESULTS_TEST_SCAN",
                trading_date=m.now().date(),
                dedupe_key=f"reserved-test-{number}",
                status="BLOCKED",
                content="",
                evidence={},
            )
        )
    await db.commit()
    with pytest.raises(x_api.XError, match="RESULT_TEST_DAILY_LIMIT"):
        await service.generate_results(db, company="Sixth company", manual=True)


async def test_tab_pause_preserves_schedules_and_blocks_approved_publish(
    db, admin_client, draft_setup, unlocked_x
):
    row, ipo, a = draft_setup
    a.schedules = {
        "IPO_OPENING": {"enabled": True, "time": "09:00"},
        "IPO_CLOSING": {"enabled": True, "time": "15:00"},
        "MARKET_DAILY": {"enabled": True, "time": "08:45", "auto_publish": True},
    }
    await db.commit()
    response = await admin_client.post(
        "/api/v1/admin/x/tab-pause", json={"tab": "ipo", "paused": True}
    )
    assert response.status_code == 200, response.text
    await db.refresh(a)
    assert service.tab_paused(a, "IPO_OPENING") and service.tab_paused(a, "IPO_CLOSING")
    assert not service.tab_paused(a, "MARKET_DAILY")
    assert service.schedules(a)["IPO_CLOSING"]["time"] == "15:00"
    assert await service.generate_scheduled(db, "IPO_OPENING") == []
    row.kind = "IPO_OPENING"
    row.status = "APPROVED"
    row.approved_at = m.now()
    await db.commit()
    with pytest.raises(x_api.XError, match="X_TAB_PAUSED"):
        await service.publish(db, row.id)
    response = await admin_client.post(
        "/api/v1/admin/x/tab-pause", json={"tab": "ipo", "paused": False}
    )
    assert response.status_code == 200
    await db.refresh(a)
    assert not service.tab_paused(a, "IPO_OPENING")
    assert service.schedules(a)["IPO_OPENING"]["enabled"]


async def test_ipo_auto_off_blocks_unapproved_queue(db, admin_client, draft_setup, unlocked_x):
    row, _, a = draft_setup
    a.auto_publish = True
    a.schedules = {"IPO_OPENING": {"enabled": True, "time": "09:00"}}
    row.kind = "IPO_OPENING"
    row.status = "QUEUED"
    row.approved_at = None
    await db.commit()
    response = await admin_client.post("/api/v1/admin/x/ipo-auto", json={"enabled": False})
    assert response.status_code == 200
    await db.refresh(a)
    assert not service.schedules(a)["IPO_OPENING"]["auto_publish"]
    assert not service.schedules(a)["IPO_CLOSING"]["auto_publish"]
    with pytest.raises(x_api.XError, match="APPROVAL_REQUIRED"):
        await service.publish(db, row.id)


async def test_outbox_does_not_let_paused_tab_block_other_tabs(
    db, draft_setup, monkeypatch, unlocked_x
):
    from contextlib import asynccontextmanager

    from apps.worker import x_publishing as worker

    row, _, a = draft_setup
    row.kind = "IPO_OPENING"
    row.status = "QUEUED"
    a.schedules = {"IPO_OPENING": {"paused": True}}
    market = m.XPost(
        trading_date=m.now().date(),
        kind="MARKET_DAILY",
        dedupe_key="unpaused-market",
        status="QUEUED",
        content="market",
        evidence={},
    )
    db.add(market)
    await db.commit()

    @asynccontextmanager
    async def session():
        yield db

    monkeypatch.setattr(worker, "Session", session)
    publish = AsyncMock()
    monkeypatch.setattr(service, "publish", publish)
    await worker.tick()
    publish.assert_awaited_once_with(db, market.id)
    assert row.status == "QUEUED" and row.attempts == 0


@pytest.fixture
def unlocked_x(monkeypatch):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lock():
        yield

    monkeypatch.setattr(service, "operation_lock", lock)


def test_openai_wire_schema_keeps_decimal_validation_on_server():
    from pydantic import ValidationError

    from packages.providers.market_research import research_schema
    from packages.shared.market_brief import Point

    schema = research_schema()
    assert schema["$defs"]["Point"]["properties"]["value"] == {"type": "number"}
    assert schema["$defs"]["Point"]["properties"]["change_pct"] == {
        "anyOf": [{"type": "number"}, {"type": "null"}]
    }

    def check(node):
        if isinstance(node, dict):
            assert not {"pattern", "format", "maxLength", "minLength"}.intersection(node)
            if node.get("type") == "object":
                assert node["additionalProperties"] is False
                assert set(node["required"]) == set(node["properties"])
            for value in node.values():
                check(value)
        elif isinstance(node, list):
            for value in node:
                check(value)

    check(schema)
    base = {
        "value": 100,
        "change_pct": None,
        "as_of": "2026-12-03T08:00:00+05:30",
        "source": "https://www.nseindia.in/",
        "trading_date": "2026-12-03",
        "verified": True,
        "context": "live",
        "label": "Nifty",
    }
    assert Point.model_validate(base).value == 100
    for change in (
        {"value": 1000001},
        {"value": "NaN"},
        {"change_pct": 101},
        {"as_of": "not-a-date"},
        {"label": "x" * 41},
    ):
        with pytest.raises(ValidationError):
            Point.model_validate({**base, **change})


async def test_openai_400_diagnostics_retained_without_sensitive_text(db, draft_setup, monkeypatch):
    import httpx

    from packages.providers import market_research

    error = market_research.response_error(
        httpx.Response(
            400,
            headers={"x-request-id": "req_safe123"},
            json={
                "error": {
                    "code": "invalid_json_schema",
                    "param": "text.format.schema",
                    "message": "private sk-secret input text",
                }
            },
        )
    )
    monkeypatch.setattr(market_research, "generate", AsyncMock(side_effect=error))
    row = await service.generate_test(db, "MARKET_DAILY")
    assert row.status == "BLOCKED" and row.api_status == 400
    assert row.request_id == "req_safe123"
    assert row.evidence["provider_code"] == "invalid_json_schema"
    assert row.evidence["parameter"] == "text.format"
    assert "private" not in str(row.evidence) and "sk-secret" not in str(row.evidence)


async def test_openai_test_failure_returns_and_audits_diagnostics(admin_client, db, monkeypatch):
    import httpx

    from apps.api import x_routes
    from packages.providers import market_research

    monkeypatch.setattr(settings(), "openai_api_key", SecretStr("sk-privatekey"))
    monkeypatch.setattr(x_routes.client, "set", AsyncMock(return_value=True))
    error = market_research.response_error(
        httpx.Response(
            400,
            headers={"x-request-id": "req_test"},
            json={
                "error": {
                    "code": "unsupported_parameter",
                    "param": "tools",
                    "message": "Unsupported parameter: tools sk-privatekey",
                }
            },
        )
    )
    monkeypatch.setattr(market_research, "connection_test", AsyncMock(side_effect=error))
    result = await admin_client.post("/api/v1/admin/x/openai-test")
    assert result.status_code == 200
    assert result.json()["openai_diagnostics"]["parameter"] == "tools"
    assert "sk-privatekey" not in result.text
    assert await db.scalar(select(m.Audit.id).where(m.Audit.action == "x.openai_test_failed"))


async def test_market_saved_draft_autoqueues_without_paid_research(db, draft_setup, monkeypatch):
    _, _, account = draft_setup
    account.auto_publish = True
    account.schedules = {"MARKET_DAILY": {"enabled": True, "time": "08:45", "auto_publish": True}}
    row = m.XPost(
        kind="MARKET_DAILY",
        trading_date=m.now().date(),
        dedupe_key=f"MARKET_DAILY:{m.now().date()}:market",
        status="DRAFT",
        content="Saved research",
        evidence={},
    )
    db.add(row)
    await db.commit()
    validate = AsyncMock()
    generate = AsyncMock(side_effect=AssertionError("Must not repeat research"))
    monkeypatch.setattr(service, "validate_post", validate)
    monkeypatch.setattr(service, "generate_market_brief", generate)
    assert (await service.generate_scheduled(db, "MARKET_DAILY"))[0].status == "QUEUED"
    validate.assert_awaited_once()
    assert row.approved_at is None
    assert not await service.generate_scheduled(db, "MARKET_DAILY")


async def test_two_closing_ipo_previews_and_generation(db, draft_setup, monkeypatch):
    from apps.api.x_routes import GenerateInput, review_sources

    _, ipo, account = draft_setup
    day = m.now().astimezone(service.IST).date()
    dates = await db.scalar(select(m.IPODate).where(m.IPODate.ipo_id == ipo.id))
    dates.open_date, dates.close_date = day - timedelta(days=4), day
    guide = await db.scalar(select(m.ApplicantGuide).where(m.ApplicantGuide.ipo_id == ipo.id))
    guide.source_url = "https://www.nseindia.in/market-data/issue-information"
    company = m.Company(name="Second Closing IPO", slug="second-closing", is_demo=False)
    db.add(company)
    await db.flush()
    second = m.IPO(
        company_id=company.id,
        status="OPEN",
        source_provider="IPOALERTS",
        source_timestamp=m.now(),
        price_high=90,
    )
    db.add(second)
    await db.flush()
    db.add(m.IPODate(ipo_id=second.id, open_date=day - timedelta(days=4), close_date=day))
    account.schedules = {"IPO_CLOSING": {"enabled": True, "time": "08:45", "auto_publish": True}}
    account.auto_publish = True
    await db.commit()
    sender = AsyncMock(side_effect=AssertionError("Review must not publish"))
    monkeypatch.setattr(x_api, "request", sender)
    review = await review_sources(GenerateInput(kind="IPO_CLOSING"), auth=None, db=db)
    items = review["review"]["items"]
    assert len(items) == 2
    assert all("IPO closes today" in item["content"] for item in items)
    assert all(all(item["checks"].values()) for item in items)
    assert not (await review_sources(GenerateInput(kind="IPO_OPENING"), auth=None, db=db))[
        "review"
    ]["items"]
    sender.assert_not_awaited()
    monkeypatch.setattr(service, "opening_image", AsyncMock(return_value=b"preview"))
    first = (await service.generate_scheduled(db, "IPO_CLOSING"))[0]
    other = (await service.generate_scheduled(db, "IPO_CLOSING"))[0]
    assert first.id != other.id and first.status == other.status == "QUEUED"
    assert not await service.generate_scheduled(db, "IPO_CLOSING")
    second.source_timestamp = m.now() - timedelta(days=10)
    await db.commit()
    review = await review_sources(GenerateInput(kind="IPO_CLOSING"), auth=None, db=db)
    blocked = next(item for item in review["review"]["items"] if item["title"] == company.name)
    assert "Preview blocked: IPO_PUBLIC_SOURCE_NOT_READY" in blocked["content"]
    assert "Fresh feed" in blocked["content"]


@pytest.mark.parametrize(
    "age,expected", [(86399, True), (86400, True), (86401, False), (-1, False)]
)
async def test_x_ipo_feed_has_fixed_24_hour_limit(db, draft_setup, monkeypatch, age, expected):
    _, ipo, _ = draft_setup
    monkeypatch.setattr(settings(), "x_max_age_hours", 168)
    ipo.source_timestamp = m.now() - timedelta(seconds=age)
    dates = await db.scalar(select(m.IPODate).where(m.IPODate.ipo_id == ipo.id))
    checks, _ = await service.public_ipo_review(db, ipo, dates)
    assert checks["Fresh feed"] is expected


async def test_ipo_review_explains_fresh_feed_after_schedule(db, draft_setup, monkeypatch):
    from apps.api.x_routes import GenerateInput, review_sources

    _, ipo, account = draft_setup
    original = m.now()
    afternoon = original.replace(hour=7, minute=1)
    monkeypatch.setattr(m, "now", lambda: afternoon)
    ipo.source_timestamp = afternoon - timedelta(seconds=37)
    account.schedules = {"IPO_OPENING": {"enabled": True, "time": "09:00", "auto_publish": True}}
    account.auto_publish = True
    await db.commit()
    result = await review_sources(GenerateInput(kind="IPO_OPENING"), auth=None, db=db)
    item = result["review"]["items"][0]
    assert item["checks"]["Fresh feed"] is True
    dispatch = item["evidence"]["publishing_status"]
    assert dispatch["within_generation_window"] is False
    assert dispatch["draft_status"] == "NOT_CREATED"
    assert dispatch["freshness_limit_hours"] == 24
    assert not await service.generate_scheduled(db, "IPO_OPENING")


async def test_manual_stale_ipo_verification_requires_review_and_never_autopublishes(
    db, draft_setup, admin_client, monkeypatch
):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lock():
        yield

    monkeypatch.setattr(service, "operation_lock", lock)
    _, ipo, account = draft_setup
    ipo.source_timestamp = m.now() - timedelta(days=3)
    account.auto_publish = True
    account.schedules = {"IPO_OPENING": {"enabled": True, "time": "08:45", "auto_publish": True}}
    await db.commit()
    row = (await service.generate_scheduled(db, "IPO_OPENING"))[0]
    assert row.status == "BLOCKED"
    response = await admin_client.post(
        f"/api/v1/admin/x/{row.id}/verify-ipo",
        json={"confirmed": False, "note": "Checked official issue schedule"},
    )
    assert response.status_code == 422
    response = await admin_client.post(
        f"/api/v1/admin/x/{row.id}/verify-ipo",
        json={"confirmed": True, "note": "Checked official issue schedule and status today"},
    )
    assert response.status_code == 200, response.text
    await db.refresh(row)
    assert row.status == "DRAFT" and row.image_png is None and row.approved_at is None
    assert row.evidence["manual_verification"]["admin_id"]
    assert not await service.generate_scheduled(db, "IPO_OPENING")
    assert (await admin_client.post(f"/api/v1/admin/x/{row.id}/publish")).status_code == 409
    assert (await admin_client.post(f"/api/v1/admin/x/{row.id}/approve")).status_code == 200
    await db.refresh(row)
    send = AsyncMock(return_value={"data": {"id": "987"}})
    monkeypatch.setattr(x_api, "request", send)
    await service.publish(db, row.id)
    assert row.status == "PUBLISHED" and send.await_count == 1


async def test_manual_ipo_override_cannot_bypass_conflicts_or_changed_data(db, draft_setup):
    _, ipo, _ = draft_setup
    ipo.source_timestamp = m.now() - timedelta(days=3)
    dates = await db.scalar(select(m.IPODate).where(m.IPODate.ipo_id == ipo.id))
    _, source = await service.public_ipo_review(db, ipo, dates)
    verification = dict(
        admin_id="admin",
        verified_at=m.now().isoformat(),
        ipo_id=ipo.id,
        source_timestamp=str(ipo.source_timestamp),
        source_url=source,
        opening_date=str(dates.open_date),
        closing_date=str(dates.close_date),
    )
    text, _ = await service.public_ipo_snapshot(db, ipo.id, manual_verification=verification)
    assert "opens today" in text
    ipo.quality = "CONFLICT"
    with pytest.raises(x_api.XError, match="IPO_PUBLIC_SOURCE_NOT_READY"):
        await service.public_ipo_snapshot(db, ipo.id, manual_verification=verification)
    ipo.quality = "UNVERIFIED"
    dates.close_date += timedelta(days=1)
    with pytest.raises(x_api.XError, match="VERIFICATION_EXPIRED_OR_CHANGED"):
        await service.public_ipo_snapshot(db, ipo.id, manual_verification=verification)
