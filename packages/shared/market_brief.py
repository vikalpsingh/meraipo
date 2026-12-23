"""Session-aware, deterministic market briefing from source-linked numeric inputs."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from packages.providers.x_api import XError
from packages.shared.config import settings

IST = ZoneInfo("Asia/Kolkata")
SECTORS = {
    "IT",
    "Media",
    "PSU Bank",
    "Private Bank",
    "Bank",
    "Auto",
    "Realty",
    "Metal",
    "Pharma",
    "FMCG",
    "Energy",
    "Financial Services",
    "Oil & Gas",
    "Healthcare",
    "Hospitals",
    "Insurance",
    "Consumer Durables",
    "Infrastructure",
    "Capital Goods",
    "Chemicals",
    "Services",
}


class Point(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: Decimal = Field(ge=-1000000, le=1000000)
    change_pct: Decimal | None = Field(ge=-100, le=100)
    previous_value: Decimal | None = None
    as_of: datetime
    source: str = Field(max_length=1000)
    trading_date: date
    verified: bool
    context: Literal["previous_close", "live", "close", "release", "indication"]
    label: str = Field(max_length=40)


class Observation(Point):
    label: str = Field(
        max_length=128,
        description="Short metric name, at most 128 characters. Put notes in data_warnings.",
    )
    metric: Literal[
        "dow",
        "nasdaq",
        "sp500",
        "nikkei",
        "hang_seng",
        "kospi",
        "brent",
        "gold_usd",
        "gold_inr",
        "usd_inr",
        "us10y",
        "fii",
        "dii",
        "vix",
        "bank_nifty",
        "nifty_500",
        "vix_provisional",
        "india_eu_trade_deal",
        "advances",
        "declines",
        "gift_level",
        "gift_premium",
        "repo_rate",
    ]
    previous_value: Decimal | None = None


class Event(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: Literal[
        "RBI_POLICY", "FED_POLICY", "INDIA_CPI", "US_CPI", "US_JOBS", "INDIA_GDP", "US_GDP", "OPEC"
    ]
    occurs_at: datetime
    observed_at: datetime
    source: str
    verified: bool


class Intelligence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    observations: list[Observation] = Field(default_factory=list, max_length=24)
    sectors: list[Point] = Field(default_factory=list, max_length=10)
    events: list[Event] = Field(default_factory=list, max_length=6)


class Inputs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    nifty: Point | None
    sensex: Point | None
    macro: Point | None
    gift_nifty: Point | None
    global_cue: Point | None
    best_sector: Point | None
    worst_sector: Point | None


class DraftTweet(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sequence: int = Field(ge=1, le=4)
    category: Literal[
        "INDIA_MARKET", "GLOBAL_MARKET", "SECTOR_WATCH", "MARKET_OUTLOOK", "MARKET_BRIEF"
    ]
    text: str = Field(max_length=25000)


class Brief(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: Inputs
    intelligence: Intelligence | None = None
    publication_status: (
        Literal["READY", "INSUFFICIENT_DATA", "SKIP_WEEKEND", "HOLIDAY_UPDATE", "VALIDATION_FAILED"]
        | None
    ) = None
    report_date: date | None = None
    tweets: list[DraftTweet] = Field(default_factory=list, max_length=4)
    tweet: str = Field(max_length=25000)
    market_bias: Literal[
        "POSITIVE", "CAUTIOUS_POSITIVE", "NEUTRAL", "CAUTIOUS_NEGATIVE", "NEGATIVE"
    ]
    character_count: int
    data_warnings: list[str] = Field(max_length=12)


def global_max_age(point, now):
    """Friday US close remains relevant on Monday; do not relax Asian live readings."""
    local = now.astimezone(IST)
    friday_close = (
        local.weekday() == 0
        and point.trading_date == local.date() - timedelta(days=3)
        and point.context in ("close", "previous_close")
        and point.label in ("Dow", "Nasdaq", "S&P 500")
    )
    return timedelta(hours=96 if friday_close else 48)


def context(now):
    from packages.shared.x_publishing import trading_day

    local = now.astimezone(IST)
    c = settings()
    if local.weekday() >= 5:
        return {
            "session": "WEEKEND",
            "market_date": str(local.date()),
            "generated_at": local.isoformat(),
        }
    trading = trading_day(c, local.date())
    previous = local.date() - timedelta(days=1)
    for _ in range(15):
        if trading_day(c, previous):
            break
        previous -= timedelta(days=1)
    else:
        raise XError("TRADING_CALENDAR_NOT_VERIFIED")
    phase = (
        "HOLIDAY"
        if not trading
        else "PRE_MARKET"
        if (local.hour, local.minute) < (9, 15)
        else "POST_MARKET"
        if (local.hour, local.minute) >= (15, 30)
        else "LIVE_MARKET"
    )
    return {
        "session": phase,
        "market_date": str(local.date()),
        "previous_session": str(previous),
        "generated_at": local.isoformat(),
    }


def render(data, now, sources):
    from urllib.parse import urlsplit

    from packages.providers.market_research import DOMAINS
    from packages.shared.x_publishing import weighted_length

    ctx = context(now)
    phase = ctx["session"]
    warnings, valid = [], {}
    if phase == "WEEKEND":
        return "SKIP_POST", {
            **ctx,
            "facts": [],
            "reason": "Weekend",
            "validation_status": "SKIPPED",
        }
    for key, point in data:
        if point is None:
            continue
        host = (urlsplit(point.source).hostname or "").lower()
        why = None
        if (
            not point.verified
            or point.source not in sources
            or not point.source.startswith("https://")
            or not any(host == d or host.endswith("." + d) for d in DOMAINS)
        ):
            why = "unverified source"
        elif (
            point.as_of.tzinfo is None
            or point.as_of > now
            or point.trading_date
            != (point.as_of.date() if key == "global_cue" else point.as_of.astimezone(IST).date())
        ):
            why = "conflicting timestamp"
        elif key in ("nifty", "sensex", "best_sector", "worst_sector"):
            expected = ctx["previous_session"] if phase == "PRE_MARKET" else ctx["market_date"]
            expected_context = {
                "PRE_MARKET": "previous_close",
                "LIVE_MARKET": "live",
                "POST_MARKET": "close",
            }.get(phase)
            clock = point.as_of.astimezone(IST)
            if str(point.trading_date) != expected or point.context != expected_context:
                why = "wrong market session"
            elif expected_context in ("close", "previous_close") and (clock.hour, clock.minute) < (
                15,
                30,
            ):
                why = "close not observed after session end"
            elif phase == "LIVE_MARKET" and (
                now - point.as_of > timedelta(minutes=15) or (clock.hour, clock.minute) < (9, 15)
            ):
                why = "stale intraday data"
            elif point.change_pct is None or (key in ("nifty", "sensex") and point.value <= 0):
                why = "missing index level or change"
            elif key.endswith("sector") and (point.label not in SECTORS):
                why = "invalid sector"
        elif key == "gift_nifty" and (
            point.context != "indication" or now - point.as_of > timedelta(minutes=60)
        ):
            why = "stale GIFT indication"
        elif key == "macro" and (
            point.context != "release"
            or point.label not in ("GDP Q1", "GDP Q2", "GDP Q3", "GDP Q4")
            or now - point.as_of > timedelta(hours=96)
        ):
            why = "unverified or stale GDP release"
        elif key == "global_cue" and (
            point.label not in ("Dow", "Nasdaq", "S&P 500", "Nikkei", "Hang Seng")
            or point.change_pct is None
            or now - point.as_of > global_max_age(point, now)
        ):
            why = "unverified or stale global cue"
        if why:
            warnings.append(key + ": " + why)
        else:
            if (
                point.previous_value is not None
                and point.change_pct is not None
                and (
                    point.previous_value <= 0
                    or abs((point.value / point.previous_value - 1) * 100 - point.change_pct)
                    > Decimal("0.05")
                )
            ):
                warnings.append(key + ": inconsistent level and percentage change")
            else:
                valid[key] = point
    evidence = {
        **ctx,
        "formatter_version": 2,
        "data_warnings": warnings,
        "sources": sorted(sources),
        "data": {k: p.model_dump(mode="json") for k, p in valid.items()},
    }
    if (phase != "HOLIDAY" and "nifty" not in valid) or (
        phase == "HOLIDAY" and "global_cue" not in valid
    ):
        return "SKIP_POST", {
            **evidence,
            "facts": [],
            "reason": "No verified core data for this session",
            "validation_status": "SKIPPED",
        }
    titles = {
        "PRE_MARKET": "Pre-Market",
        "LIVE_MARKET": "Market Update",
        "POST_MARKET": "Market Close",
        "HOLIDAY": "Markets Closed",
    }
    day = now.astimezone(IST)
    header = f"📊 {titles[phase]} | {day.day} {day:%b %Y}"
    lines = {}
    if phase == "HOLIDAY":
        lines["closure"] = "NSE/BSE closed today."
    if "macro" in valid:
        lines["macro"] = f"🇮🇳 {valid['macro'].label}: {valid['macro'].value:+.2f}%"
    for key, label in [("nifty", "Nifty"), ("sensex", "Sensex")]:
        if key in valid:
            p = valid[key]
            prefix = (
                "Previous close: "
                if phase == "PRE_MARKET"
                else "📈 "
                if p.change_pct >= 0
                else "📉 "
            )
            lines[key] = f"{prefix}{label} {p.value:,.0f} ({p.change_pct:+.2f}%)"
    if "gift_nifty" in valid and phase in ("PRE_MARKET", "LIVE_MARKET"):
        lines["cue"] = f"GIFT Nifty: {valid['gift_nifty'].value:+,.0f} pts"
    elif "global_cue" in valid:
        p = valid["global_cue"]
        lines["cue"] = f"🌎 {p.label}: {p.change_pct:+.2f}%"
    for key in ("best_sector", "worst_sector"):
        if key in valid:
            p = valid[key]
            lines[key] = f"{p.label}: {p.change_pct:+.2f}%"
    direction = valid.get("nifty") or valid["global_cue"]
    move = direction.change_pct
    bias = "CAUTIOUS_POSITIVE" if move > 0 else "CAUTIOUS_NEGATIVE" if move < 0 else "NEUTRAL"
    takeaway = (
        "Positive bias; watch follow-through."
        if move > 0
        else "Risk-off; watch volatility."
        if move < 0
        else "Mixed cues; wait for direction."
    )
    cue = valid.get("gift_nifty") or valid.get("global_cue")
    cue_move = (cue.value if "gift_nifty" in valid else cue.change_pct) if cue else None
    if phase in ("PRE_MARKET", "LIVE_MARKET") and cue_move is not None and move * cue_move < 0:
        bias = "NEUTRAL"
        takeaway = "Mixed cues; wait for confirmation."
    if phase == "POST_MARKET":
        takeaway = (
            "Positive close; watch next-session cues."
            if bias == "CAUTIOUS_POSITIVE"
            else "Weak close; watch next-session cues."
            if bias == "CAUTIOUS_NEGATIVE"
            else "Flat close; watch next-session cues."
        )
    tags = "#StockMarket #Nifty" if "nifty" in valid else "#StockMarket"

    def compose():
        return "\n".join([header, *lines.values(), "Outlook: " + takeaway, tags])

    text = compose()
    for key in ("worst_sector", "sensex"):
        if weighted_length(text) > 280 and key in lines:
            del lines[key]
            warnings.append(key + ": omitted to fit")
            text = compose()
    if weighted_length(text) > 280:
        takeaway = (
            "Cautiously positive."
            if bias == "CAUTIOUS_POSITIVE"
            else "Cautious; watch risk."
            if bias == "CAUTIOUS_NEGATIVE"
            else "Wait for direction."
        )
        text = compose()
    if weighted_length(text) > 280:
        tags = "#StockMarket"
        text = compose()
    for key in ("best_sector", "cue", "macro"):
        if weighted_length(text) > 280 and key in lines:
            del lines[key]
            warnings.append(key + ": omitted to fit")
            text = compose()
    if weighted_length(text) > 280:
        raise XError("AI_DRAFT_TOO_LONG")
    if weighted_length(text + "\nhttps://meraipo.com") <= 280:
        text += "\nhttps://meraipo.com"
    return text, {
        **evidence,
        "facts": [
            {
                "claim": k,
                "as_of": p.as_of.isoformat(),
                "trading_date": str(p.trading_date),
                "url": p.source,
            }
            for k, p in valid.items()
        ],
        "market_bias": bias,
        "character_count": weighted_length(text),
        "validation_status": "VALID",
        "data_warnings": warnings,
    }


def rerender(evidence, now):
    values = {key: evidence.get("data", {}).get(key) for key in Inputs.model_fields}
    return render(Inputs.model_validate(values), now, set(evidence.get("sources", [])))


def render_thread(evidence, now):
    """Three deterministic posts from the same independently validated observations."""
    from packages.shared.x_publishing import weighted_length

    _, fresh = rerender(evidence, now)
    data = fresh.get("data", {})
    if fresh.get("validation_status") != "VALID" or not all(
        key in data for key in ("nifty", "global_cue", "best_sector", "worst_sector")
    ):
        error = XError("MARKET_THREAD_INSUFFICIENT_EVIDENCE")
        error.review = {
            **fresh,
            "reason": "A three-post thread needs verified India, global and sector data.",
        }
        raise error
    day = now.astimezone(IST)
    phase = fresh["session"]
    label = {
        "PRE_MARKET": "Previous close",
        "LIVE_MARKET": "Intraday",
        "POST_MARKET": "Closing levels",
    }.get(phase, "Market data")
    first = [f"📊 India Market | {day.day} {day:%b %Y} · 1/3", label + ":"]
    for key, name in (("nifty", "Nifty"), ("sensex", "Sensex")):
        if key in data:
            p = data[key]
            first.append(f"{name} {Decimal(p['value']):,.0f} ({Decimal(p['change_pct']):+.2f}%)")
    first.extend(["Global cues & sector moves below ↓", "#StockMarket"])
    p = data["global_cue"]
    second = [
        f"🌍 Global markets | {day.day} {day:%b} · 2/3",
        f"{p['label']} {Decimal(p['value']):,.0f} ({Decimal(p['change_pct']):+.2f}%)",
        f"As of {datetime.fromisoformat(p['as_of']).astimezone(IST):%d %b, %H:%M} IST",
        "Global moves offer context; they do not guarantee India's direction.",
    ]
    third = [f"🧭 Sector watch | {day.day} {day:%b} · 3/3", label + ":"]
    for key, icon in (("best_sector", "📈"), ("worst_sector", "📉")):
        p = data[key]
        third.append(f"{icon} {p['label']}: {Decimal(p['change_pct']):+.2f}%")
    third.append("Watch whether these moves continue.\nhttps://meraipo.com")
    parts = ["\n".join(lines) for lines in (first, second, third)]
    if any(weighted_length(part) > 280 for part in parts):
        raise XError("MARKET_THREAD_TOO_LONG")
    return parts
