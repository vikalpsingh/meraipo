"""Administrator-only X connection and approval workflow."""

import base64
import hashlib
import json
import secrets
from typing import Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel, Field, StrictBool
from sqlalchemy import select

from apps.api.cache import client
from apps.api.security import admin
from packages.database import models as m
from packages.database.session import get_session
from packages.providers import x_api
from packages.shared import x_publishing as service
from packages.shared.config import settings
from packages.shared.market_config import decrypt_secret, encrypt_secret

router = APIRouter(prefix="/admin/x")


def audit(db, auth, action, key=None):
    db.add(m.Audit(admin_id=auth[0].id, action="x." + action, entity_id=key, changes={}))


def configured():
    c = settings()
    if (
        not c.x_enabled
        or not c.x_client_id
        or not c.x_client_secret.get_secret_value()
        or c.x_redirect_uri != c.public_origin.rstrip("/") + "/api/v1/admin/x/callback"
        or not c.x_redirect_uri.startswith("https://")
        or len(c.config_encryption_key.get_secret_value()) < 32
    ):
        raise HTTPException(
            409, "Configure X credentials, encryption and the exact HTTPS callback on the server."
        )
    return c


@router.get("")
async def overview(auth=Depends(admin), db=Depends(get_session)):
    from packages.shared.x_metrics import summary

    a = await service.account(db)
    rows = (await db.scalars(select(m.XPost).order_by(m.XPost.created_at.desc()).limit(50))).all()
    today = m.now().astimezone(service.IST).date()
    test_ipos = (
        await db.execute(
            select(m.IPO.id, m.Company.name)
            .join(m.Company, m.Company.id == m.IPO.company_id)
            .join(m.IPODate, m.IPODate.ipo_id == m.IPO.id)
            .where(
                m.Company.is_demo.is_(False),
                m.IPO.status.in_(["OPEN", "UPCOMING"]),
                m.IPODate.open_date <= today,
                m.IPODate.close_date >= today,
            )
            .order_by(m.Company.name)
            .limit(200)
        )
    ).all()
    budget = await service.monthly_usage(db, a, today)
    await db.commit()
    return {
        "schedules": service.schedules(a),
        "market_analytics": await summary(db),
        "openai_configured": bool(settings().openai_api_key.get_secret_value()),
        "enabled": settings().x_enabled,
        "connected": bool(a.tokens),
        "username": a.username,
        "auto_publish": a.auto_publish,
        "error": a.error_code,
        **budget,
        "daily_limit": settings().x_daily_attempt_limit,
        "test_ipos": [{"id": row.id, "name": row.name} for row in test_ipos],
        "posts": [
            {
                "has_image": bool(row.image_png),
                **{
                    k: getattr(row, k)
                    for k in (
                        "kind",
                        "id",
                        "content",
                        "status",
                        "evidence",
                        "post_id",
                        "created_at",
                        "approved_at",
                        "published_at",
                        "attempted_at",
                        "attempts",
                        "error_code",
                        "api_status",
                        "request_id",
                    )
                },
            }
            for row in rows
        ],
    }


@router.post("/market-share")
async def market_share(auth=Depends(admin)):
    from packages.providers.market_share import preview

    return {"share_preview": await preview(m.now().astimezone(service.IST).date())}


@router.post("/connect")
async def connect(auth=Depends(admin), db=Depends(get_session)):
    c = configured()
    # One outstanding flow per administrator session; opaque secrets remain encrypted in Redis.
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    key = "x:oauth:" + auth[1].id
    await client.set(
        key, encrypt_secret(json.dumps({"state": state, "verifier": verifier})), ex=600
    )
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    )
    audit(db, auth, "connect_started")
    await db.commit()
    return {
        "url": "https://x.com/i/oauth2/authorize?"
        + urlencode(
            dict(
                response_type="code",
                client_id=c.x_client_id,
                redirect_uri=c.x_redirect_uri,
                scope=x_api.SCOPES,
                state=state,
                code_challenge=challenge,
                code_challenge_method="S256",
            )
        )
    }


@router.get("/callback")
async def callback(
    state: str = Query("", max_length=200),
    code: str = Query("", max_length=2048),
    error: str = Query("", max_length=100),
    auth=Depends(admin),
    db=Depends(get_session),
):
    c = configured()
    raw = await client.getdel("x:oauth:" + auth[1].id)
    if not raw:
        raise HTTPException(400, "X connection expired. Start again.")
    flow = json.loads(decrypt_secret(raw))
    if not secrets.compare_digest(state, flow["state"]) or error or not code:
        raise HTTPException(400, "X authorization was declined or invalid. Start again.")
    try:
        async with service.operation_lock():
            a = await service.account(db)
            tokens = await x_api.exchange(
                dict(
                    grant_type="authorization_code",
                    code=code,
                    redirect_uri=c.x_redirect_uri,
                    code_verifier=flow["verifier"],
                )
            )
            user = await x_api.identity(tokens["access_token"])
            if a.user_id and a.user_id != user["id"]:
                raise x_api.XError("ACCOUNT_ID_CHANGED")
            x_api.save_tokens(a, tokens)
            a.user_id, a.username, a.connected_at = user["id"], user["username"], m.now()
            a.auto_publish = False
            audit(db, auth, "connected")
            await db.commit()
    except x_api.XError as exc:
        raise HTTPException(409, exc.code) from None
    return RedirectResponse(
        c.public_origin.rstrip("/") + "/meraadmin",
        status_code=303,
        headers={"Referrer-Policy": "no-referrer", "Cache-Control": "no-store"},
    )


@router.post("/disconnect")
async def disconnect(auth=Depends(admin), db=Depends(get_session)):
    async with service.operation_lock():
        a = await service.account(db)
        error = None
        if a.tokens:
            tokens = json.loads(decrypt_secret(a.tokens))
            try:
                c = settings()
                await x_api.request(
                    "POST",
                    "/2/oauth2/revoke",
                    data={
                        "token": tokens["refresh_token"],
                        "client_id": c.x_client_id,
                        "token_type_hint": "refresh_token",
                    },
                    auth=(c.x_client_id, c.x_client_secret.get_secret_value()),
                )
            except x_api.XError:
                error = "REVOCATION_UNCONFIRMED_REVOKE_IN_X_SETTINGS"
        a.tokens = a.expires_at = None
        a.auto_publish, a.error_code = False, error
        audit(db, auth, "disconnected")
        await db.commit()
    return {"message": error or "Disconnected. Automatic publishing is off."}


class AutoInput(BaseModel):
    enabled: StrictBool


class MonthlyLimitInput(BaseModel):
    limit: int = Field(strict=True, ge=1, le=500)


@router.post("/monthly-limit")
async def monthly_limit(data: MonthlyLimitInput, auth=Depends(admin), db=Depends(get_session)):
    async with service.operation_lock():
        a = await service.account(db)
        a.schedules = {**(a.schedules or {}), "monthly_limit": data.limit}
        audit(db, auth, "monthly_limit", str(data.limit))
        await db.commit()
    return {"message": f"Monthly limit saved: {data.limit} attempts. Effective immediately."}


class TabPauseInput(BaseModel):
    tab: Literal["ipo", "market", "results"]
    paused: StrictBool


@router.post("/tab-pause")
async def tab_pause(data: TabPauseInput, auth=Depends(admin), db=Depends(get_session)):
    async with service.operation_lock():
        a = await service.account(db)
        values = service.schedules(a)
        for kind in service.TAB_KINDS[data.tab]:
            if kind in values:
                values[kind]["paused"] = data.paused
        a.schedules = {**(a.schedules or {}), **values}
        audit(db, auth, "tab_paused" if data.paused else "tab_resumed", data.tab)
        await db.commit()
    return {
        "message": "Tab paused: new scheduled research and unsent posts are held. A request already sent to X cannot be recalled."
        if data.paused
        else "Tab resumed with its saved schedules and automation preferences."
    }


@router.post("/ipo-auto")
async def ipo_auto(data: AutoInput, auth=Depends(admin), db=Depends(get_session)):
    async with service.operation_lock():
        a = await service.account(db)
        if data.enabled:
            configured()
            if not a.tokens:
                raise HTTPException(409, "Connect @MeraIPO first.")
        values = service.schedules(a)
        for kind in ("IPO_OPENING", "IPO_CLOSING"):
            values[kind]["auto_publish"] = data.enabled
        a.schedules = {**(a.schedules or {}), **values}
        audit(db, auth, "ipo_auto_on" if data.enabled else "ipo_auto_off")
        await db.commit()
    return {
        "message": "IPO automation saved for opening and closing posts. Enable their schedules and the global automatic-publishing switch to publish."
    }


class ScheduleInput(BaseModel):
    kind: Literal["MARKET_DAILY", "IPO_OPENING", "IPO_CLOSING", "RESULTS_DAILY"]
    enabled: StrictBool
    time: str = Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
    research_time: str | None = Field(default=None, pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
    validation_time: str | None = Field(default=None, pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")


@router.post("/schedule")
async def save_schedule(data: ScheduleInput, auth=Depends(admin), db=Depends(get_session)):
    async with service.operation_lock():
        a = await service.account(db)
        value = service.schedules(a)
        value[data.kind] = {**value[data.kind], "enabled": data.enabled, "time": data.time}
        if data.kind == "MARKET_DAILY":
            value[data.kind]["schedule_version"] = 2
            for key in ("research_time", "validation_time"):
                if key in data.model_fields_set:
                    if getattr(data, key) is None:
                        value[data.kind].pop(key, None)
                    else:
                        value[data.kind][key] = getattr(data, key)

            def minutes(clock):
                return int(clock[:2]) * 60 + int(clock[3:])

            publish_at = minutes(data.time)
            research_at = (
                minutes(value[data.kind]["research_time"])
                if value[data.kind].get("research_time")
                else publish_at - 10
            )
            validation_at = (
                minutes(value[data.kind]["validation_time"])
                if value[data.kind].get("validation_time")
                else publish_at - 5
            )
            if (
                not 0 <= research_at < validation_at < publish_at < 9 * 60 + 15
                or publish_at - research_at > 60
            ):
                raise HTTPException(
                    422, "Use research < validation < publishing before 09:15 IST, within one hour."
                )
        a.schedules = {**(a.schedules or {}), **value}
        audit(db, auth, "schedule_changed", data.kind)
        await db.commit()
    return {"message": "Schedule saved in IST. Disabled types also block queued publishing."}


@router.post("/market-auto")
async def market_auto(data: AutoInput, auth=Depends(admin), db=Depends(get_session)):
    async with service.operation_lock():
        a = await service.account(db)
        if data.enabled:
            configured()
            if not a.tokens or not await db.scalar(
                select(m.XPost.id)
                .where(
                    m.XPost.kind.in_(["MARKET_DAILY", "MARKET_TEST"]),
                    m.XPost.status == "PUBLISHED",
                    m.XPost.approved_at.is_not(None),
                )
                .limit(1)
            ):
                raise HTTPException(
                    409,
                    "First review and successfully publish an approved daily market update. Automatic research can still contain errors; retain source monitoring.",
                )
        value = service.schedules(a)
        value["MARKET_DAILY"]["auto_publish"] = data.enabled
        a.schedules = {**(a.schedules or {}), **value}
        audit(db, auth, "market_auto_on" if data.enabled else "market_auto_off")
        await db.commit()
    return {
        "message": "Market automation preference saved. The global auto-publish control must also be enabled."
    }


class GenerateInput(BaseModel):
    kind: Literal["MARKET_DAILY", "IPO_OPENING", "IPO_CLOSING"]


class ResultsTestInput(BaseModel):
    company: str = Field(min_length=2, max_length=120)


@router.post("/results-test")
async def results_test(data: ResultsTestInput, auth=Depends(admin), db=Depends(get_session)):
    configured()
    company = data.company.strip()
    if len(company) < 2:
        raise HTTPException(422, "Enter a company name or exchange symbol.")
    async with service.operation_lock():
        rows = await service.generate_results(db, company=company, manual=True)
        audit(db, auth, "results_test", rows[0].id)
        await db.commit()
    return {
        "message": rows[0].error_code
        or "Results research saved. Review the scan and company rows below; only companies passing both strict growth thresholds can be published."
    }


@router.post("/results-generate")
async def results_generate(auth=Depends(admin), db=Depends(get_session)):
    configured()
    async with service.operation_lock():
        rows = await service.generate_results(db, manual=True)
        audit(db, auth, "results_today", rows[0].id)
        await db.commit()
    return {
        "message": rows[0].error_code
        or "Today's results scan loaded. Review company drafts below. This action does not publish automatically."
    }


@router.post("/results-auto")
async def results_auto(data: AutoInput, auth=Depends(admin), db=Depends(get_session)):
    async with service.operation_lock():
        a = await service.account(db)
        if data.enabled:
            configured()
            if not a.tokens or not await db.scalar(
                select(m.XPost.id)
                .where(
                    m.XPost.kind.in_(["RESULTS_POST", "RESULTS_TEST"]),
                    m.XPost.status == "PUBLISHED",
                    m.XPost.approved_at.is_not(None),
                )
                .limit(1)
            ):
                raise HTTPException(
                    409, "First successfully publish an approved quarterly-results test or post."
                )
        value = service.schedules(a)
        value["RESULTS_DAILY"]["auto_publish"] = data.enabled
        a.schedules = {**(a.schedules or {}), **value}
        audit(db, auth, "results_auto_on" if data.enabled else "results_auto_off")
        await db.commit()
    return {
        "message": "Results automation saved. Enable its schedule and the global publishing switch to send qualifying posts automatically."
    }


class ContentTestInput(BaseModel):
    kind: Literal["MARKET_DAILY", "IPO_OPENING"]
    ipo_id: str | None = Field(default=None, max_length=36)


@router.post("/content-test")
async def content_test(data: ContentTestInput, auth=Depends(admin), db=Depends(get_session)):
    configured()
    if data.kind == "IPO_OPENING" and not data.ipo_id:
        raise HTTPException(422, "Choose a currently open IPO.")
    if data.kind == "MARKET_DAILY" and not settings().openai_api_key.get_secret_value():
        raise HTTPException(409, "OPENAI_NOT_CONFIGURED")
    async with service.operation_lock():
        row = await service.generate_test(
            db, data.kind, data.ipo_id if data.kind == "IPO_OPENING" else None
        )
        audit(db, auth, "content_test", row.id)
        await db.commit()
    return {
        "test_id": row.id,
        "message": row.error_code
        or (
            "SKIP_POST: no post will be sent. See the saved explanation."
            if row.status == "SKIPPED"
            else "Test content loaded. Review the text, sources and image, then Approve and Publish now. This can create a real public X post."
        ),
    }


class ManualDraftInput(BaseModel):
    content: str = Field(min_length=1, max_length=4000)


class ThreadEditInput(BaseModel):
    parts: list[str] = Field(min_length=1, max_length=4)


@router.post("/{post_id}/thread-edit")
async def edit_thread(
    post_id: str, data: ThreadEditInput, auth=Depends(admin), db=Depends(get_session)
):
    from packages.shared.morning_brief import build, validate_edits

    async with service.operation_lock():
        row = await db.get(m.XPost, post_id)
        if (
            not row
            or row.attempts
            or row.evidence.get("thread_parent")
            or row.status not in ("DRAFT", "APPROVED")
            or not row.evidence.get("morning_format")
        ):
            raise HTTPException(409, "Only an unattempted morning post or thread can be edited.")
        try:
            canonical, _ = build(row.evidence, m.now())
            validate_edits(
                canonical,
                data.parts,
                25000 if row.evidence.get("morning_format") == "morning-premium-v1" else 280,
            )
        except x_api.XError as exc:
            raise HTTPException(409, exc.code) from None
        row.content = data.parts[0]
        row.content_hash = hashlib.sha256(row.content.encode()).hexdigest()
        row.evidence = {
            **row.evidence,
            "thread_parts": data.parts,
            "thread_edited": True,
            "character_count": service.weighted_length(row.content),
        }
        row.approved_at = row.approved_by = None
        row.status = "DRAFT"
        audit(db, auth, "thread_edited", row.id)
        await db.commit()
    return {
        "message": "Validated line order saved. Approval has been cleared; review the complete thread again."
    }


@router.post("/{post_id}/thread-resume")
async def resume_thread(post_id: str, auth=Depends(admin), db=Depends(get_session)):
    async with service.operation_lock():
        row = await db.get(m.XPost, post_id)
        if (
            not row
            or row.status != "FAILED"
            or not row.evidence.get("thread_parts")
            or row.evidence.get("recovery_authorized")
            or row.attempts > 1
        ):
            raise HTTPException(
                409,
                "Only a definitively failed thread part can be resumed once. Uncertain sends must be reconciled on X.",
            )
        try:
            await service.validate_post(db, row)
        except x_api.XError as exc:
            raise HTTPException(409, exc.code) from None
        row.evidence = {**row.evidence, "recovery_authorized": True}
        row.approved_by, row.approved_at = auth[0].id, m.now()
        row.status, row.error_code = "QUEUED", None
        audit(db, auth, "thread_resume", row.id)
        await db.commit()
    return {
        "message": "Only this failed part is queued once. Confirmed earlier posts will not be resent; spending and freshness checks still apply."
    }


@router.post("/{post_id}/regenerate")
async def regenerate_market(post_id: str, auth=Depends(admin), db=Depends(get_session)):
    from packages.shared.market_brief import rerender

    async with service.operation_lock():
        row = await db.get(m.XPost, post_id)
        if not row or row.kind not in ("MARKET_DAILY", "MARKET_TEST"):
            raise HTTPException(404, "Market draft not found")
        if row.evidence.get("thread_parent"):
            raise HTTPException(409, "Thread replies cannot be regenerated independently.")
        if row.attempts or row.status not in ("DRAFT", "BLOCKED", "APPROVED", "SKIPPED"):
            raise HTTPException(409, "Only an unattempted, unqueued draft can be regenerated.")
        if row.trading_date != m.now().astimezone(service.IST).date():
            raise HTTPException(
                409, "Generate today's draft; historical drafts cannot be repurposed."
            )
        if row.evidence.get("publication_status") == "INSUFFICIENT_DATA":
            from packages.providers.market_research import indian_close_from_saved

            text, evidence = indian_close_from_saved(row.evidence, m.now())
            if text == "SKIP_POST":
                raise HTTPException(409, evidence["reason"])
        elif row.evidence.get("formatter_version") == 2:
            text, evidence = rerender(row.evidence, m.now())
        else:
            raise HTTPException(409, "Generate a new structured market draft first.")
        try:
            await service.assign_content(
                db,
                row,
                text,
                {
                    **row.evidence,
                    **evidence,
                    **(
                        {"morning_format": "morning-premium-v1"}
                        if row.evidence.get("morning_format")
                        else {}
                    ),
                    "thread_edited": False,
                    "model": "deterministic regeneration",
                },
                prepare_thread=bool(
                    row.evidence.get("thread_parts") or row.evidence.get("morning_format")
                ),
            )
        except x_api.XError as exc:
            raise HTTPException(409, exc.code) from None
        row.status = "SKIPPED" if text == "SKIP_POST" else "DRAFT"
        row.trading_date = m.now().astimezone(service.IST).date()
        row.approved_at = row.approved_by = row.error_code = None
        audit(db, auth, "market_regenerated", row.id)
        await db.commit()
    return {
        "message": "Regenerated from retained data and revalidated for this session. No paid request or X post was made; review and approve again."
    }


@router.post("/openai-test")
async def openai_test(auth=Depends(admin), db=Depends(get_session)):
    from packages.providers.market_research import connection_test

    if not settings().openai_api_key.get_secret_value():
        raise HTTPException(409, "OPENAI_NOT_CONFIGURED")
    if not await client.set("x:openai:connection-test", "reserved", nx=True, ex=300):
        raise HTTPException(429, "Wait five minutes between OpenAI connection tests.")
    audit(db, auth, "openai_test_requested")
    await db.commit()
    try:
        result = await connection_test()
    except x_api.XError as exc:
        diagnostics = {"error_code": exc.code, **getattr(exc, "review", {})}
        db.add(m.Audit(admin_id=auth[0].id, action="x.openai_test_failed", changes=diagnostics))
        await db.commit()
        return {
            "message": "OpenAI connection test failed: " + exc.code,
            "openai_diagnostics": diagnostics,
        }
    return {
        "message": "OpenAI responded. Review the test text before publishing; no X post has been sent.",
        "openai_test": result,
    }


@router.post("/manual-draft")
async def manual_draft(data: ManualDraftInput, auth=Depends(admin), db=Depends(get_session)):
    import hashlib

    configured()
    content = data.content.strip()
    if not content or service.weighted_length(content) > 280:
        raise HTTPException(422, "Enter a non-empty post within X's 280 weighted-character limit.")
    day = m.now().astimezone(service.IST).date()
    digest = hashlib.sha256(content.encode()).hexdigest()
    async with service.operation_lock():
        key = f"MANUAL:{day}:{digest}"
        existing = await db.scalar(select(m.XPost).where(m.XPost.dedupe_key == key))
        if existing:
            return {
                "id": existing.id,
                "message": "This text already exists in today's ledger. Review that post; no duplicate was created.",
            }
        row = m.XPost(
            kind="MANUAL",
            trading_date=day,
            dedupe_key=key,
            content=content,
            content_hash=digest,
            status="DRAFT",
            evidence={"origin": "admin_entered", "review_required": True},
        )
        db.add(row)
        await db.flush()
        audit(db, auth, "manual_draft_created", row.id)
        await db.commit()
    return {
        "id": row.id,
        "message": "Manual draft saved. Review it below, Approve, then Publish now to send a real public post to @MeraIPO.",
    }


@router.post("/review")
async def review_sources(data: GenerateInput, auth=Depends(admin), db=Depends(get_session)):
    """Read stored sources without paid research, publishing or changing approval."""
    now = m.now()
    day = now.astimezone(service.IST).date()
    items = []
    if data.kind in ("IPO_OPENING", "IPO_CLOSING"):
        account = await service.account(db)
        schedule = service.schedules(account)[data.kind]
        local = now.astimezone(service.IST)
        rows = (
            await db.execute(
                select(m.IPO, m.IPODate, m.ApplicantGuide, m.Company)
                .join(m.IPODate, m.IPODate.ipo_id == m.IPO.id)
                .join(m.Company, m.Company.id == m.IPO.company_id)
                .outerjoin(m.ApplicantGuide, m.ApplicantGuide.ipo_id == m.IPO.id)
                .where(
                    (m.IPODate.close_date if data.kind == "IPO_CLOSING" else m.IPODate.open_date)
                    == day,
                    m.Company.is_demo.is_(False),
                )
                .order_by(m.Company.name)
                .limit(100)
            )
        ).all()
        for ipo, dates, _guide, company in rows:
            checks, source = await service.public_ipo_review(
                db, ipo, dates, closing=data.kind == "IPO_CLOSING"
            )
            try:
                content, _ = await service.public_ipo_snapshot(
                    db, ipo.id, closing=data.kind == "IPO_CLOSING"
                )
                preview_status = "Ready for draft generation"
            except x_api.XError as exc:
                failed = ", ".join(name for name, passed in checks.items() if not passed)
                content = f"Preview blocked: {exc.code}." + (f" Check: {failed}." if failed else "")
                preview_status = exc.code
            saved = await db.scalar(
                select(m.XPost).where(m.XPost.dedupe_key == f"{data.kind}:{day}:{ipo.id}")
            )
            dispatch = {
                "server_enabled": settings().x_enabled,
                "account_connected": bool(account.tokens),
                "tab_paused": service.tab_paused(account, data.kind),
                "schedule_enabled": schedule["enabled"],
                "scheduled_time_ist": schedule["time"],
                "within_generation_window": bool(service.due(schedule, local)),
                "global_auto_publish": account.auto_publish,
                "type_auto_publish": schedule.get("auto_publish", False),
                "draft_status": saved.status if saved else "NOT_CREATED",
                "draft_id": saved.id if saved else None,
                "draft_error": saved.error_code if saved else None,
                "freshness_limit_hours": 24,
                "note": "Pull only previews. Automatic generation runs for one hour after the scheduled time. Outside that window, Generate next eligible draft creates a draft for manual approval; it does not auto-publish.",
            }
            items.append(
                {
                    "title": company.name,
                    "content": content,
                    "checks": checks,
                    "evidence": {
                        "preview_status": preview_status,
                        "publishing_status": dispatch,
                        "opening_date": str(dates.open_date),
                        "closing_date": str(dates.close_date),
                        "source": source,
                        "source_timestamp": str(ipo.source_timestamp),
                    },
                }
            )
    else:
        rows = (
            await db.scalars(
                select(m.XPost)
                .where(
                    m.XPost.kind.in_(["MARKET_DAILY", "MARKET_TEST"]), m.XPost.trading_date == day
                )
                .order_by(m.XPost.created_at.desc())
            )
        ).all()
        for row in rows:
            items.append(
                {
                    "title": row.kind + " · " + row.status,
                    "content": row.content or "No publishable draft saved.",
                    "checks": {},
                    "evidence": row.evidence
                    or {
                        "reason": row.error_code,
                        "note": (
                            "OpenAI's original rejection details were not retained for this run. HTTP 400 indicates a request validation failure, not missing market evidence. Check the request schema/model/tool configuration; updated workers retain safe error diagnostics for future requests."
                            if row.error_code == "OPENAI_HTTP_400"
                            else "Older blocked runs did not retain the research explanation."
                        ),
                    },
                }
            )
    return {
        "message": f"{len(items)} item(s) loaded for review. No email, X post or paid research request was sent.",
        "review": {"kind": data.kind, "items": items},
    }


@router.post("/generate")
async def generate_type(data: GenerateInput, auth=Depends(admin), db=Depends(get_session)):
    configured()
    async with service.operation_lock():
        rows = await service.generate_scheduled(db, data.kind, manual=True)
        audit(db, auth, "generate", data.kind)
        await db.commit()
    return {
        "message": (rows[0].error_code or "Draft created.")
        if rows
        else "No new eligible draft. Check enabled state, trading calendar and today's ledger."
    }


@router.get("/{key}/image")
async def image(key: str, auth=Depends(admin), db=Depends(get_session)):
    row = await db.get(m.XPost, key)
    if not row or not row.image_png:
        raise HTTPException(404, "Image unavailable")
    return Response(row.image_png, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.post("/auto")
async def auto(data: AutoInput, auth=Depends(admin), db=Depends(get_session)):
    async with service.operation_lock():
        a = await service.account(db)
        if data.enabled:
            configured()
            if not a.tokens:
                raise HTTPException(
                    409,
                    "Connect @MeraIPO before enabling automatic IPO publishing. Market automation still requires a successful approved market post.",
                )
        a.auto_publish = data.enabled
        audit(db, auth, "auto_on" if data.enabled else "auto_off")
        await db.commit()
    return {"message": "Publishing mode saved."}


@router.post("/draft")
async def draft(auth=Depends(admin), db=Depends(get_session)):
    async with service.operation_lock():
        row = await service.generate(db)
        audit(db, auth, "draft", row.id)
        await db.commit()
    return {"message": row.error_code or "Draft ready for approval."}


class IPOManualVerificationInput(BaseModel):
    confirmed: StrictBool
    note: str = Field(min_length=10, max_length=1000)


@router.post("/{key}/verify-ipo")
async def verify_ipo(
    key: str, data: IPOManualVerificationInput, auth=Depends(admin), db=Depends(get_session)
):
    if not data.confirmed or len(data.note.strip()) < 10:
        raise HTTPException(422, "Confirm verification and record the source you checked.")
    async with service.operation_lock():
        row = await db.get(m.XPost, key, with_for_update=True)
        today = m.now().astimezone(service.IST).date()
        if (
            not row
            or row.kind not in ("IPO_OPENING", "IPO_CLOSING")
            or row.attempts
            or row.status not in ("BLOCKED", "DRAFT")
            or row.trading_date != today
        ):
            raise HTTPException(409, "Only today's unattempted IPO draft can be manually verified.")
        prefix = f"{row.kind}:{today}:"
        if not row.dedupe_key or not row.dedupe_key.startswith(prefix):
            raise HTTPException(409, "IPO draft identity unavailable; generate today's draft.")
        ipo_id = row.dedupe_key[len(prefix) :]
        ipo = await db.get(m.IPO, ipo_id)
        dates = await db.scalar(select(m.IPODate).where(m.IPODate.ipo_id == ipo_id))
        if not ipo or not dates:
            raise HTTPException(409, "IPO source unavailable.")
        _, source = await service.public_ipo_review(
            db, ipo, dates, closing=row.kind == "IPO_CLOSING"
        )
        verification = dict(
            admin_id=auth[0].id,
            verified_at=m.now().isoformat(),
            note=data.note.strip(),
            ipo_id=ipo_id,
            source_timestamp=str(ipo.source_timestamp),
            source_url=source,
            opening_date=str(dates.open_date),
            closing_date=str(dates.close_date),
        )
        try:
            text, evidence = await service.public_ipo_snapshot(
                db, ipo_id, closing=row.kind == "IPO_CLOSING", manual_verification=verification
            )
            evidence.update(
                manual_verification=verification, quote_key=await service.quote_key(db, ipo_id)
            )
            await service.assign_content(db, row, text, evidence)
        except x_api.XError as exc:
            raise HTTPException(409, exc.code) from None
        row.image_png = None  # Manual date verification does not verify stale GMP imagery.
        row.status, row.error_code = "DRAFT", None
        row.approved_at = row.approved_by = None
        audit(db, auth, "ipo_manually_verified", row.id)
        await db.commit()
    return {
        "message": "Manual verification recorded. Review the text-only draft, then Approve and Publish now. Automatic publishing remains off for this draft."
    }


@router.post("/{key}/approve")
async def approve(key: str, auth=Depends(admin), db=Depends(get_session)):
    row = await db.get(m.XPost, key, with_for_update=True)
    if not row or row.status not in ("DRAFT", "FAILED"):
        raise HTTPException(409, "Only a draft or definitively failed post can be approved.")
    try:
        await service.validate_post(db, row)
    except x_api.XError as exc:
        raise HTTPException(409, exc.code) from None
    row.status, row.approved_by, row.approved_at = "APPROVED", auth[0].id, m.now()
    audit(db, auth, "approved", row.id)
    await db.commit()
    return {"message": "Approved. Use Publish now to post."}


@router.post("/{key}/publish")
async def publish_now(key: str, auth=Depends(admin), db=Depends(get_session)):
    configured()
    row = await db.get(m.XPost, key, with_for_update=True)
    if not row or row.status != "APPROVED":
        raise HTTPException(409, "Approve this draft first.")
    row.status = "QUEUED"
    audit(db, auth, "publish_requested", row.id)
    await db.commit()
    # The minute outbox recovers broker failures without losing or duplicating the request.
    return {
        "message": "Queued for publishing. The worker will recheck sources and spending limits."
    }
