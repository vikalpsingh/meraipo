"""Versioned morning briefing: structured observations, deterministic public copy."""

from datetime import date, timedelta
from decimal import Decimal
from urllib.parse import urlsplit

from packages.providers.x_api import XError
from packages.shared.market_brief import (
    IST,
    SECTORS,
    Intelligence,
    Observation,
    Point,
    global_max_age,
    rerender,
)

BRAND = "MeraIPO Morning Market Brief"
VERSION = "morning-v1"
URL = "https://www.meraipo.com/"


def validate_edits(canonical, edited, limit=280):
    """Only rearrange verified whole lines; new facts/claims require fresh research."""
    from packages.shared.x_publishing import weighted_length

    if len(canonical) != len(edited):
        raise XError("THREAD_EDIT_REQUIRES_VERIFIED_LINES")
    for original, proposed in zip(canonical, edited, strict=True):
        before, after = original.splitlines(), proposed.splitlines()
        if (
            before[:2] != after[:2]
            or sorted(before[2:]) != sorted(after[2:])
            or weighted_length(proposed) > limit
            or (URL in proposed and after[-1] != URL)
        ):
            raise XError("THREAD_EDIT_REQUIRES_VERIFIED_LINES")


def approved_parts(evidence, now):
    canonical, report = build(evidence, now)
    if evidence.get("thread_edited"):
        validate_edits(
            canonical,
            evidence["thread_parts"],
            25000 if evidence.get("morning_format") == "morning-premium-v1" else 280,
        )
        return evidence["thread_parts"], report
    return canonical, report


LABELS = {
    "dow": "Dow",
    "nasdaq": "Nasdaq",
    "sp500": "S&P 500",
    "nikkei": "Nikkei",
    "hang_seng": "Hang Seng",
    "brent": "Brent $/bbl",
    "gold_usd": "Gold $/oz",
    "gold_inr": "24K gold ₹/10g",
    "usd_inr": "USD/INR",
    "us10y": "US 10Y %",
    "fii": "FII net ₹ Cr",
    "dii": "DII net ₹ Cr",
    "vix": "India VIX",
    "bank_nifty": "Bank Nifty",
    "advances": "Advances",
    "declines": "Declines",
    "gift_level": "GIFT Nifty",
    "gift_premium": "GIFT vs spot pts",
    "repo_rate": "RBI repo rate %",
}
EVENTS = {
    "RBI_POLICY": "RBI policy",
    "FED_POLICY": "Fed policy",
    "INDIA_CPI": "India inflation",
    "US_CPI": "US inflation",
    "US_JOBS": "US jobs data",
    "INDIA_GDP": "India GDP",
    "US_GDP": "US GDP",
    "OPEC": "OPEC meeting",
}


def source_ok(source, sources):
    from packages.providers.market_research import DOMAINS

    host = (urlsplit(source).hostname or "").lower()
    return (
        source in sources
        and source.startswith("https://")
        and any(host == d or host.endswith("." + d) for d in DOMAINS)
    )


def validated(evidence, now):
    _, core = rerender(evidence, now)
    if core.get("session") != "PRE_MARKET" or core.get("validation_status") != "VALID":
        raise XError("MORNING_CORE_DATA_NOT_READY")
    if not all(key in core.get("data", {}) for key in ("nifty", "sensex")):
        raise XError("MORNING_INDICES_MISSING")
    intelligence = Intelligence.model_validate(evidence.get("intelligence") or {})
    sources = set(evidence.get("sources", []))
    valid, warnings = {}, []
    for p in intelligence.observations:
        age = (
            timedelta(hours=96 if now.astimezone(IST).weekday() == 0 else 48)
            if p.metric in {"dow", "nasdaq", "sp500", "fii", "dii"}
            else timedelta(hours=18)
        )
        if p.metric.startswith("gift") or p.metric in {"nikkei", "hang_seng"}:
            age = timedelta(minutes=60)
        if p.metric in ("dow", "nasdaq", "sp500"):
            age = global_max_age(p.model_copy(update={"label": LABELS[p.metric]}), now)
        if p.metric == "repo_rate":
            age = timedelta(hours=96)
        okay = (
            p.verified
            and source_ok(p.source, sources)
            and p.as_of.tzinfo
            and now - age <= p.as_of <= now
        )
        okay = (
            okay
            and str(p.trading_date) in {str(p.as_of.date()), str(p.as_of.astimezone(IST).date())}
            if p.as_of.tzinfo
            else False
        )
        if p.metric in {"fii", "dii", "vix", "bank_nifty", "advances", "declines"}:
            okay = okay and str(p.trading_date) == core["previous_session"]
        if p.metric == "repo_rate":
            okay = okay and p.context == "release" and 0 <= p.value <= 100 and p.change_pct is None
        if p.previous_value is not None and p.change_pct is not None:
            okay = (
                okay
                and p.previous_value > 0
                and abs((p.value / p.previous_value - 1) * 100 - p.change_pct) <= Decimal("0.05")
            )
        if okay:
            valid[p.metric] = p
        else:
            warnings.append(p.metric + ": unverified, stale or inconsistent")
    sectors = []
    for p in intelligence.sectors:
        if (
            p.verified
            and source_ok(p.source, sources)
            and p.as_of.tzinfo
            and p.as_of <= now
            and str(p.trading_date) == core["previous_session"]
            and p.context == "previous_close"
            and p.as_of.astimezone(IST).date() == p.trading_date
            and p.as_of.astimezone(IST).hour >= 15
            and p.label in SECTORS
            and p.change_pct is not None
        ):
            sectors.append(p)
    for key in ("best_sector", "worst_sector"):
        if key in core["data"]:
            sectors.append(Point.model_validate(core["data"][key]))
    sectors = sorted(
        {p.label: p for p in sectors}.values(), key=lambda p: p.change_pct, reverse=True
    )
    events = [
        e
        for e in intelligence.events
        if e.verified
        and source_ok(e.source, sources)
        and e.observed_at.tzinfo
        and e.occurs_at.tzinfo
        and now - timedelta(hours=48) <= e.observed_at <= now
        and e.occurs_at >= now
        and e.occurs_at.astimezone(IST).date() == now.astimezone(IST).date()
    ]
    return core, valid, sectors, sorted(events, key=lambda e: e.occurs_at), warnings


def build(evidence, now):
    from packages.shared.x_publishing import weighted_length

    core, points, sectors, events, warnings = validated(evidence, now)
    globals_ = [points[k] for k in ("dow", "nasdaq", "sp500", "nikkei", "hang_seng") if k in points]
    if not globals_ and core["data"].get("global_cue"):
        globals_ = [Point.model_validate(core["data"]["global_cue"])]
    if not globals_ or len(sectors) < 2:
        raise XError("MORNING_GLOBAL_OR_SECTORS_MISSING")
    extras = [
        points[k]
        for k in ("repo_rate", "brent", "usd_inr", "gold_usd", "us10y", "fii", "dii")
        if k in points
    ]
    count = 4 if events or extras else 3
    premium = evidence.get("morning_format") == "morning-premium-v1"
    single = evidence.get("morning_format") == "morning-single-v1"
    v2 = premium or single or evidence.get("morning_format") == "morning-v2"
    if v2 and count != 4:
        failure = XError("MORNING_OUTLOOK_INSUFFICIENT_DATA")
        failure.review = {
            "publication_status": "INSUFFICIENT_DATA",
            "tweets": [],
            "reason": "Four posts require verified outlook/event observations; no filler is generated.",
        }
        raise failure
    day = now.astimezone(IST)

    def heading(i, name):
        if v2:
            title = {
                "India": BRAND,
                "Global": "Global Market Pulse",
                "Sectors": "India Sector Watch",
                "Outlook": "Market Outlook",
            }[name]
            return f"{title}\n{day.day} {day:%b %Y} · {i}/{count}"
        return f"{BRAND}\n{day.day} {day:%b %Y} · {i}/{count} · {name}"

    cue = points.get("gift_premium")
    bias = "Mixed opening cues."
    if cue:
        bias = (
            "Opening bias: positive, not assured."
            if cue.value > 0
            else "Opening bias: cautious."
            if cue.value < 0
            else bias
        )
    elif globals_[0].change_pct is not None:
        bias = (
            "Global cues positive; open uncertain."
            if globals_[0].change_pct > 0
            else "Global cues cautious; open uncertain."
        )
    india = ["Previous close:"]
    for key, label in (("nifty", "Nifty"), ("sensex", "Sensex")):
        p = core["data"][key]
        india.append(f"{label} {Decimal(p['value']):,.0f} ({Decimal(p['change_pct']):+.2f}%)")
    if cue:
        india.append(f"GIFT vs spot: {cue.value:+,.0f} pts")
    india.append(bias)
    global_lines = []
    for p in globals_:
        label = LABELS[p.metric] if isinstance(p, Observation) else p.label
        change = f" ({p.change_pct:+.2f}%)" if p.change_pct is not None else ""
        global_lines.append(
            f"{label} {p.value:,.0f}{change} · {p.as_of.astimezone(IST):%d %b %H:%M} IST"
        )
    sector_lines = ["Previous session sector returns:"]
    # Alternate stronger/weaker observations so the character budget preserves both sides.
    selected = [p for pair in zip(sectors[:3], reversed(sectors[-3:]), strict=False) for p in pair]
    sector_lines += [
        f"{p.label} {p.change_pct:+.2f}%" for p in {p.label: p for p in selected}.values()
    ]
    outlook = [f"{EVENTS[e.code]} · {e.occurs_at.astimezone(IST):%H:%M} IST" for e in events]
    outlook += [
        f"{LABELS[p.metric]} {p.value:,.2f} · {p.as_of.astimezone(IST):%d %b}" for p in extras
    ]
    if v2:
        outlook.append("Watch incoming data; direction is not assured.")
    sections = [("India", india), ("Global", global_lines), ("Sectors", sector_lines)]
    if count == 4:
        sections.append(("Outlook", outlook))
    parts = []
    for i, (name, lines) in enumerate([] if premium else sections, 1):
        suffix = ("\n" + URL) if i == count and not v2 else ""
        text = heading(i, name)
        for line in lines:
            if weighted_length(text + "\n" + line + suffix) <= 280:
                text += "\n" + line
        text += suffix
        if text == heading(i, name) + suffix:
            raise XError("MORNING_EMPTY_CARD")
        parts.append(text)
    if premium:
        titles = [
            "India Market Update",
            "Global Market Pulse",
            "India Sector Watch",
            "Market Outlook",
        ]
        text = (
            f"{BRAND} | {day.day} {day:%b %Y}\n\n"
            + "\n\n".join(
                title + "\n" + "\n".join(lines)
                for title, (_, lines) in zip(titles, sections, strict=True)
            )
            + "\n\n#Nifty #StockMarket"
        )
        if weighted_length(text) > 25000:
            raise XError("MARKET_PREMIUM_POST_TOO_LONG")
        parts = [text]
    if single:
        parts = [single_post(core, globals_, sectors, events, extras, day)]
    return parts, {
        "report_date": str(day.date()),
        "generated_at_ist": day.isoformat(),
        "market_status": "TRADING_DAY",
        "publication_status": "READY",
        "format_version": "morning-premium-v1"
        if premium
        else "morning-single-v1"
        if single
        else "morning-v2"
        if v2
        else VERSION,
        "market_sentiment": bias,
        "data_quality": {
            "core_data_verified": True,
            "warnings": warnings,
            "missing_fields": [key for key in LABELS if key not in points],
        },
        "sources": [
            {"metric": key, "url": p.source, "observed_at": p.as_of.isoformat()}
            for key, p in points.items()
        ]
        + [
            {"metric": e.code, "url": e.source, "observed_at": e.observed_at.isoformat()}
            for e in events
        ]
        + core.get("facts", []),
        "tweets": [
            {
                "sequence": i + 1,
                "category": "MARKET_BRIEF" if single or premium else sections[i][0],
                "text": text,
                "character_count": weighted_length(text),
            }
            for i, text in enumerate(parts)
        ],
    }


def single_post(core, globals_, sectors, events, extras, day):
    """Compose four sourced sections within one standard-post budget, never split."""
    from packages.shared.x_publishing import weighted_length

    n, s = core["data"]["nifty"], core["data"]["sensex"]
    p = globals_[0]
    name = LABELS[p.metric] if isinstance(p, Observation) else p.label
    global_value = f"{p.change_pct:+.2f}%" if p.change_pct is not None else f"{p.value:,.0f}"
    global_line = f"Global: {name} {global_value} ({p.as_of:%d %b})"
    outlook = (
        f"{EVENTS[events[0].code]} {events[0].occurs_at.astimezone(IST):%H:%M} IST"
        if events
        else f"{LABELS[extras[0].metric]} {extras[0].value:,.2f} ({extras[0].as_of:%d %b})"
    )
    sector_options = [
        f"{sectors[0].label} {sectors[0].change_pct:+.2f}%; {sectors[-1].label} {sectors[-1].change_pct:+.2f}%",
        f"{sectors[0].label} {sectors[0].change_pct:+.2f}% (leader)",
    ]
    previous = date.fromisoformat(core["previous_session"]).strftime("%d %b")
    india_options = [
        f"India: Nifty {Decimal(n['value']):,.0f} {Decimal(n['change_pct']):+.2f}%; Sensex {Decimal(s['value']):,.0f} {Decimal(s['change_pct']):+.2f}% (prev {previous})",
        f"India: Nifty {Decimal(n['change_pct']):+.2f}%; Sensex {Decimal(s['change_pct']):+.2f}% (prev {previous})",
    ]
    for india in india_options:
        for sectors_text in sector_options:
            text = f"MeraIPO | {day.day} {day:%b %Y}\n{india}\n{global_line}\nSectors: {sectors_text}\nOutlook: {outlook}\n#Nifty #StockMarket"
            if weighted_length(text) <= 280:
                return text
    raise XError("MARKET_SINGLE_POST_TOO_LONG")
