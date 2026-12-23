"""Bounded, source-backed research. A model draft is not verified exchange data."""

import hashlib
import json
import logging
import re
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from packages.providers.x_api import XError
from packages.shared.config import settings

logger = logging.getLogger(__name__)


def safe_text(value, limit=12000):
    text = str(value or "")
    secret = settings().openai_api_key.get_secret_value()
    if secret:
        text = text.replace(secret, "[REDACTED]")
    text = re.sub(r"sk-[A-Za-z0-9_-]+|Bearer\s+\S+", "[REDACTED]", text)
    return text[:limit]


def response_diagnostics(response, body):
    payload = response.json()
    output = payload.get("output", [])
    return {
        "http_status": response.status_code,
        "request_id": safe_text(response.headers.get("x-request-id"), 100),
        "model": body["model"],
        "response_status": safe_text(payload.get("status"), 80),
        "response_id": safe_text(payload.get("id"), 100),
        "output_text": safe_text(
            "".join(
                part.get("text", part.get("refusal", ""))
                for item in output
                if item.get("type") == "message"
                for part in item.get("content", [])
            )
        ),
        "schema_sha256": hashlib.sha256(
            json.dumps(body.get("text", {}), sort_keys=True).encode()
        ).hexdigest(),
    }


DOMAINS = [
    "nseindia.com",
    "nseindia.in",
    "bseindia.com",
    "nasdaq.com",
    "spglobal.com",
    "cmegroup.com",
    "ice.com",
    "reuters.com",
    "moneycontrol.com",
    "economictimes.indiatimes.com",
    "bloomberg.com",
    "nseix.com",
    "rbi.org.in",
    "sebi.gov.in",
]

PROMPT_VERSION = "morning-premium-v1"
MARKET_PROMPT = (
    Path(__file__)
    .with_name("prompts")
    .joinpath("morning_market_premium.txt")
    .read_text(encoding="utf-8")
)


def response_error(response):
    """Classify known provider codes without exposing raw bodies or credentials."""
    code = "OPENAI_HTTP_" + str(response.status_code)
    if response.status_code == 429:
        try:
            error = response.json().get("error", {})
            provider_code = error.get("code") or error.get("type")
        except (ValueError, AttributeError, TypeError):
            provider_code = None
        if provider_code in (
            "insufficient_quota",
            "billing_hard_limit_reached",
            "billing_not_active",
        ):
            code = "OPENAI_QUOTA_EXHAUSTED"
        elif provider_code in ("rate_limit_exceeded", "rate_limit_error"):
            code = "OPENAI_RATE_LIMITED"
    try:
        detail = response.json().get("error", {})
        if not isinstance(detail, dict):
            detail = {}
    except (ValueError, TypeError, AttributeError):
        detail = {}
    known_codes = {
        "invalid_json_schema",
        "invalid_request_error",
        "unsupported_parameter",
        "unsupported_value",
        "model_not_found",
        "invalid_value",
        "insufficient_quota",
        "rate_limit_exceeded",
    }
    provider_code = detail.get("code") or detail.get("type")
    provider_code = (
        provider_code
        if isinstance(provider_code, str) and provider_code in known_codes
        else "unclassified"
    )
    param = detail.get("param")
    # Store only known parameter groups, never arbitrary provider text or input values.
    parameter = next(
        (
            name
            for name in (
                "text.format",
                "tools",
                "tool_choice",
                "model",
                "max_output_tokens",
                "max_tool_calls",
                "include",
                "input",
            )
            if isinstance(param, str)
            and (param == name or param.startswith(name + ".") or param.startswith(name + "["))
        ),
        "not supplied",
    )
    request_id = response.headers.get("x-request-id", "")
    request_id = request_id if re.fullmatch(r"req_[A-Za-z0-9_-]{1,90}", request_id) else None
    failure = XError(code, response.status_code, request_id)
    failure.review = {
        "reason": "OpenAI rejected the request before a publishable draft was generated."
        if response.status_code == 400
        else "OpenAI request failed; no publishable draft was generated.",
        "provider_code": provider_code,
        "parameter": parameter,
        "http_status": response.status_code,
        "request_id": request_id,
        "model": settings().openai_market_model,
        "next_step": "Check the structured output schema, model/tool compatibility and named request parameter. Do not repeatedly retry the same request.",
    }
    # Known request-validation messages are useful; arbitrary echoed input is not retained.
    message = detail.get("message", "")
    if isinstance(message, str) and message.startswith(
        (
            "Invalid schema",
            "Unsupported parameter",
            "Unsupported value",
            "Invalid value for",
            "The model",
        )
    ):
        failure.review["provider_message"] = safe_text(message, 1500)
    logger.warning("openai_request_failed %s", json.dumps(failure.review))
    return failure


def research_schema():
    """Portable wire schema; Python retains the complete validation constraints."""
    from packages.shared.market_brief import Brief

    schema = Brief.model_json_schema()
    schema["properties"]["tweets"]["maxItems"] = 1
    schema["$defs"]["DraftTweet"]["properties"]["category"]["enum"] = ["MARKET_BRIEF"]
    fields = schema["$defs"]["Point"]["properties"]
    # Decimal's generated number|string union includes a negative-lookahead regex.
    # Ask for JSON numbers instead; Pydantic still validates ranges and finiteness.
    fields["value"] = {"type": "number"}
    fields["change_pct"] = {"anyOf": [{"type": "number"}, {"type": "null"}]}
    fields["previous_value"] = {"anyOf": [{"type": "number"}, {"type": "null"}]}
    observation = schema["$defs"]["Observation"]["properties"]
    observation["value"] = {"type": "number"}
    for name in ("change_pct", "previous_value"):
        observation[name] = {"anyOf": [{"type": "number"}, {"type": "null"}]}

    def portable(node):
        if isinstance(node, dict):
            node.pop("default", None)
            if node.get("type") == "object" and "properties" in node:
                node["required"] = list(node["properties"])
            for keyword in ("pattern", "format", "minLength", "maxLength"):
                node.pop(keyword, None)
            for child in node.values():
                portable(child)
        elif isinstance(node, list):
            for child in node:
                portable(child)

    portable(schema)
    return schema


class Fact(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claim: str = Field(max_length=500)
    as_of: datetime
    url: str = Field(max_length=1000)


class Research(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ready: bool
    text: str = Field(max_length=280)
    facts: list[Fact] = Field(max_length=12)
    reason: str = Field(max_length=500)


def rejection(field, reason):
    error = XError("AI_RESEARCH_INVALID")
    error.review = {"validation_field": field, "reason": reason}
    return error


def indian_close_from_saved(evidence, now):
    from packages.shared.market_brief import Inputs

    raw = evidence.get("data", {})
    data = Inputs(
        **{key: raw.get(key) if key in ("nifty", "sensex") else None for key in Inputs.model_fields}
    )
    return indian_close(data, now, set(evidence.get("sources", [])))


def indian_close(inputs, now, sources):
    """Rebuild only from validated benchmarks, never from rejected model prose."""
    from packages.shared.market_brief import Inputs, render

    data = Inputs(
        **{
            key: getattr(inputs, key) if key in ("nifty", "sensex") else None
            for key in Inputs.model_fields
        }
    )
    text, evidence = render(data, now, sources)
    missing = [key for key in ("nifty", "sensex") if key not in evidence.get("data", {})]
    if missing or evidence.get("session") != "PRE_MARKET":
        return "SKIP_POST", {
            **evidence,
            "facts": [],
            "publication_status": "INSUFFICIENT_DATA",
            "tweets": [],
            "validation_field": ", ".join("data." + k for k in missing) or "session",
            "reason": "; ".join(evidence.get("data_warnings", []))
            or "Both verified previous-session closes are required before market open.",
        }
    return text, {
        **evidence,
        "morning_format": PROMPT_VERSION,
        "prompt_version": PROMPT_VERSION,
        "brief_scope": "INDIA_CLOSE_ONLY",
        "publication_status": "READY",
        "provider_status": "INSUFFICIENT_DATA",
        "reason": "Optional evidence incomplete. Only verified Indian closes retained.",
        "intelligence": {},
        "review_required": True,
    }


def validate_result(payload, now):
    if payload.get("status") != "completed":
        if (payload.get("incomplete_details") or {}).get("reason") == "max_output_tokens":
            raise XError("AI_RESEARCH_TOKEN_LIMIT")
        raise XError("AI_RESEARCH_INCOMPLETE")
    output = payload.get("output", [])
    sources = {
        s["url"]
        for item in output
        if item.get("type") == "web_search_call"
        for s in item.get("action", {}).get("sources", [])
        if s.get("url")
    }
    parts = [
        part for item in output if item.get("type") == "message" for part in item.get("content", [])
    ]
    raw_text = "".join(p.get("text", "") for p in parts if p.get("type") == "output_text")
    try:
        decoded = json.loads(raw_text)
        if "data" in decoded:
            from packages.shared.market_brief import Brief, render

            brief = Brief.model_validate(decoded)
            if brief.publication_status is not None:
                from packages.shared.x_publishing import weighted_length

                if str(brief.report_date) != str(now.astimezone(ZoneInfo("Asia/Kolkata")).date()):
                    raise XError("AI_REPORT_DATE_MISMATCH")
                if brief.publication_status != "READY":
                    if brief.tweets:
                        raise rejection("tweets", "Non-ready responses must not contain a draft.")
                    if brief.publication_status == "INSUFFICIENT_DATA":
                        return indian_close(brief.data, now, sources)
                    return "SKIP_POST", {
                        "publication_status": brief.publication_status,
                        "reason": "; ".join(brief.data_warnings) or brief.publication_status,
                        "generated_at": now.isoformat(),
                        "facts": [],
                        "tweets": [],
                        "prompt_version": PROMPT_VERSION,
                        "morning_format": PROMPT_VERSION,
                        "data": brief.data.model_dump(mode="json"),
                        "intelligence": brief.intelligence.model_dump(mode="json")
                        if brief.intelligence
                        else {},
                        "sources": sorted(sources),
                    }
                single = len(brief.tweets) == 1 and brief.tweets[0].category == "MARKET_BRIEF"
                expected = (
                    ["MARKET_BRIEF"]
                    if single
                    else ["INDIA_MARKET", "GLOBAL_MARKET", "SECTOR_WATCH", "MARKET_OUTLOOK"]
                )
                if (
                    len(brief.tweets) != len(expected)
                    or [t.sequence for t in brief.tweets] != list(range(1, len(expected) + 1))
                    or [t.category for t in brief.tweets] != expected
                    or any(
                        not t.text.strip()
                        or weighted_length(t.text) > (25000 if single else 280)
                        or re.search(r"https?://|www\.", t.text, re.I)
                        for t in brief.tweets
                    )
                    or (not single and "meraipo" in brief.tweets[3].text.casefold())
                ):
                    raise rejection(
                        "tweets", "Invalid sequence, category, length, link or branding."
                    )
                if single and (not brief.data.nifty or not brief.data.sensex):
                    return indian_close(brief.data, now, sources)
            text, evidence = render(brief.data, now, sources)
            if (
                brief.publication_status == "READY"
                and single
                and not {"nifty", "sensex"} <= evidence.get("data", {}).keys()
            ):
                return indian_close(brief.data, now, sources)
            return text, {
                **evidence,
                "intelligence": brief.intelligence.model_dump(mode="json")
                if brief.intelligence
                else {},
                "morning_format": (PROMPT_VERSION if single else "morning-v2")
                if brief.publication_status
                else "morning-v1",
                "prompt_version": PROMPT_VERSION,
                "proposed_tweets": [t.model_dump() for t in brief.tweets],
                "response_id": payload.get("id"),
                "model": settings().openai_market_model,
                "usage": payload.get("usage", {}),
                "review_required": True,
            }
    except ValidationError as exc:
        issue = exc.errors(include_input=False, include_url=False)[0]
        path = ".".join(map(str, issue["loc"]))
        if issue["type"] == "extra_forbidden":
            path = "response"
        raise rejection(path, safe_text(issue["msg"], 200)) from exc
    except (ValueError, TypeError) as exc:
        raise rejection("response", "Invalid JSON or response structure.") from exc
    try:
        research = Research.model_validate_json(
            "".join(p.get("text", "") for p in parts if p.get("type") == "output_text")
        )
    except (ValidationError, ValueError) as exc:
        raise XError("AI_RESEARCH_INVALID") from exc
    if research.text.strip() == "SKIP_POST":
        return "SKIP_POST", {
            "reason": research.reason,
            "generated_at": now.isoformat(),
            "facts": [],
        }
    if not research.ready or not research.facts:
        return "SKIP_POST", {
            "reason": research.reason,
            "unverified_preview": research.text,
            "review_only": True,
            "generated_at": now.isoformat(),
            "facts": [],
        }
    for fact in research.facts:
        host = (urlsplit(fact.url).hostname or "").lower()
        if (
            fact.url not in sources
            or not fact.url.startswith("https://")
            or not any(host == d or host.endswith("." + d) for d in DOMAINS)
            or fact.as_of.tzinfo is None
            or not now - timedelta(hours=96) <= fact.as_of <= now
        ):
            raise XError("AI_SOURCE_OR_DATE_INVALID")
    # Sources remain private admin evidence; only the plain-text post goes to X.
    text = research.text.strip()
    if re.search(r"https?://|www\.|\[[^\]]+\]\(|```|\*\*", text) or re.findall(r"#[\w]+", text) != [
        "#StockMarket"
    ]:
        raise XError("AI_POST_FORMAT_INVALID")
    from packages.shared.x_publishing import weighted_length

    if weighted_length(text) > 280:
        raise XError("AI_DRAFT_TOO_LONG")
    return text, {
        "facts": [f.model_dump(mode="json") for f in research.facts],
        "generated_at": now.isoformat(),
        "response_id": payload.get("id"),
        "model": settings().openai_market_model,
        "usage": payload.get("usage", {}),
        "review_required": True,
    }


async def generate(now):
    c = settings()
    if not c.openai_api_key.get_secret_value():
        raise XError("OPENAI_NOT_CONFIGURED")
    local = now.astimezone(ZoneInfo("Asia/Kolkata"))
    if local.weekday() >= 5:
        return "SKIP_POST", {"reason": "Weekend", "generated_at": now.isoformat(), "facts": []}
    from packages.shared.market_brief import Brief, context

    research_context = context(now)
    research_context["data"] = {
        key: None for key in Brief.model_fields["data"].annotation.model_fields
    }
    schema = research_schema()
    # Strict output requires every property, including nested object fields.
    body = {
        "model": c.openai_market_model,
        "store": False,
        "max_output_tokens": 8192,
        "max_tool_calls": 3,
        "tools": [{"type": "web_search", "filters": {"allowed_domains": DOMAINS}}],
        "tool_choice": "required",
        "include": ["web_search_call.action.sources"],
        "text": {
            "format": {
                "type": "json_schema",
                "name": "market_brief",
                "strict": True,
                "schema": schema,
            }
        },
        "instructions": MARKET_PROMPT,
        "input": json.dumps(research_context),
    }
    try:
        async with httpx.AsyncClient(timeout=50, follow_redirects=False) as client:
            response = await client.post(
                "https://api.openai.com/v1/responses",
                json=body,
                headers={"Authorization": "Bearer " + c.openai_api_key.get_secret_value()},
            )
        if response.status_code != 200:
            raise response_error(response)
        diagnostics = response_diagnostics(response, body)
        try:
            text, evidence = validate_result(response.json(), now)
        except XError as exc:
            exc.review = {**getattr(exc, "review", {}), "openai_response": diagnostics}
            exc.status = response.status_code
            exc.request_id = diagnostics["request_id"]
            logger.warning(
                "openai_validation_failed code=%s request_id=%s model=%s",
                exc.code,
                exc.request_id,
                c.openai_market_model,
            )
            raise
        if evidence.get("formatter_version") == 2:
            evidence = {**evidence, "morning_format": PROMPT_VERSION}
        return text, {**evidence, "openai_response": diagnostics}
    except (httpx.HTTPError, json.JSONDecodeError) as exc:
        failure = XError("OPENAI_REQUEST_UNCERTAIN_NO_AUTO_RETRY")
        failure.review = {
            "validation_field": "OpenAI transport",
            "reason": f"{type(exc).__name__}: completion unknown. No automatic retry; check provider usage before retrying.",
        }
        logger.warning("market_research_uncertain type=%s", type(exc).__name__)
        raise failure from exc


async def connection_test():
    """Small paid connectivity check, deliberately without market claims or web search."""
    import time

    c = settings()
    if not c.openai_api_key.get_secret_value():
        raise XError("OPENAI_NOT_CONFIGURED")
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            response = await client.post(
                "https://api.openai.com/v1/responses",
                headers={"Authorization": "Bearer " + c.openai_api_key.get_secret_value()},
                json={
                    "model": c.openai_market_model,
                    "store": False,
                    "max_output_tokens": 500,
                    "input": "Write one short plain-text message under 180 characters announcing a MeraIPO integration test. Explicitly say this is a test, not a market update. Include no market figures, investment advice, URLs or hashtags.",
                },
            )
        if response.status_code != 200:
            raise response_error(response)
        payload = response.json()
        if payload.get("status") != "completed":
            raise XError("OPENAI_TEST_INCOMPLETE")
        text = "".join(
            p.get("text", "")
            for item in payload.get("output", [])
            if item.get("type") == "message"
            for p in item.get("content", [])
            if p.get("type") == "output_text"
        ).strip()
        if not text or len(text) > 2000:
            raise XError("OPENAI_TEST_INVALID_RESPONSE")
        return {
            "text": text,
            "model": c.openai_market_model,
            "elapsed_ms": round((time.monotonic() - started) * 1000),
        }
    except (httpx.HTTPError, json.JSONDecodeError) as exc:
        raise XError("OPENAI_TEST_UNCERTAIN_NO_AUTO_RETRY") from exc
