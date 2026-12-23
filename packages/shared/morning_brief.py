"""Versioned morning briefing: structured observations, deterministic public copy."""

from datetime import date, time, timedelta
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
    "kospi": "KOSPI",
    "hang_seng": "Hang Seng",
    "brent": "Brent $/bbl",
    "gold_usd": "Gold $/oz",
    "gold_inr": "24K gold ₹/10g",
    "usd_inr": "USD/INR",
    "us10y": "US 10Y %",
    "fii": "FII net ₹ Cr",
    "dii": "DII net ₹ Cr",
    "vix": "India VIX",
    "vix_provisional": "India VIX (provisional)",
    "nifty_500": "Nifty 500",
    "india_eu_trade_deal": "India–EU trade agreement",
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
    seen = set()
    for p in intelligence.observations:
        if p.metric in seen:
            valid.pop(p.metric, None)
            warnings.append(p.metric + ": duplicate observations omitted")
            continue
        seen.add(p.metric)
        age = (
            timedelta(hours=96 if now.astimezone(IST).weekday() == 0 else 48)
            if p.metric in {"dow", "nasdaq", "sp500", "fii", "dii"}
            else timedelta(hours=18)
        )
        if p.metric.startswith("gift") or p.metric in {"nikkei", "hang_seng", "kospi"}:
            age = timedelta(minutes=60)
        if p.metric in ("dow", "nasdaq", "sp500"):
            age = global_max_age(p.model_copy(update={"label": LABELS[p.metric]}), now)
        if p.metric in {
            "vix",
            "vix_provisional",
            "nifty_500",
            "bank_nifty",
            "advances",
            "declines",
        }:
            age = timedelta(hours=96)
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
        if p.metric in {
            "fii",
            "dii",
            "vix",
            "vix_provisional",
            "nifty_500",
            "bank_nifty",
            "advances",
            "declines",
        }:
            okay = okay and str(p.trading_date) == core["previous_session"]
        if p.metric == "repo_rate":
            okay = okay and p.context == "release" and 0 <= p.value <= 100 and p.change_pct is None
        if p.metric in {"vix", "vix_provisional", "nifty_500", "bank_nifty"}:
            okay = okay and p.context == "previous_close" and p.value > 0
        if p.metric == "india_eu_trade_deal":
            okay = okay and p.context == "release" and p.value == 1 and p.change_pct is None
        if p.metric in {"advances", "declines"}:
            okay = okay and p.value >= 0 and p.value == int(p.value)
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
            and p.as_of.astimezone(IST).time() >= time(15, 30)
            and (
                p.previous_value is None
                or (
                    p.previous_value > 0
                    and p.change_pct is not None
                    and abs((p.value / p.previous_value - 1) * 100 - p.change_pct)
                    <= Decimal("0.05")
                )
            )
            and p.label in SECTORS
            and p.change_pct is not None
        ):
            sectors.append(p)
    for key in ("best_sector", "worst_sector"):
        if key in core["data"]:
            sectors.append(Point.model_validate(core["data"][key]))
    conflicts = {
        p.label
        for p in sectors
        for q in sectors
        if p.label == q.label and (p.value, p.change_pct) != (q.value, q.change_pct)
    }
    sectors = sorted(
        {p.label: p for p in sectors if p.label not in conflicts}.values(),
        key=lambda p: p.change_pct,
        reverse=True,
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


def premium_post(core, points, markets, quotes, sectors, events, day):
    def marker(change):
        return "🟢" if change and change > 0 else "🔴" if change else "•"

    changes = [p.change_pct for p in markets if p.change_pct is not None]
    up = sum(c > 0 for c in changes)
    down = sum(c < 0 for c in changes)
    lead = (
        f"Global indices: {up} up, {down} down, {len(changes) - up - down} flat" if changes else ""
    )
    cue = points.get("gift_premium")
    if cue:
        lead = f"GIFT vs spot: {cue.value:+,.0f} pts" + (f" · {lead}" if lead else "")
    crude = points.get("brent")
    oil = crude.change_pct if crude else None
    headline = []
    if "india_eu_trade_deal" in points:
        headline.append("India–EU trade agreement")
    elif down or up:
        headline.append(
            "Global gains" if up > down else "Global weakness" if down > up else "Mixed global cues"
        )
    if oil:
        headline.append("rising crude" if oil > 0 else "falling crude")
    title = (
        " vs ".join(headline)
        if len(headline) == 2 and oil > 0 and ("india_eu_trade_deal" in points or up > down)
        else " and ".join(headline)
    )
    blocks = [f"{BRAND.upper()} | {day:%d %b %Y}".upper()]
    if title:
        blocks.append("⚖️ " + title.upper())
    if changes or cue:
        blocks.append(
            lead
            + (". Higher oil prices can raise India’s import costs." if oil and oil > 0 else "")
        )
    prior = date.fromisoformat(core["previous_session"])
    india = [f"🇮🇳 India Market Update · {prior:%d %b} close"]
    for key, name in (
        ("nifty", "Nifty"),
        ("sensex", "Sensex"),
        ("bank_nifty", "Bank Nifty"),
        ("nifty_500", "Nifty 500"),
    ):
        p = (
            points.get(key)
            if key in {"bank_nifty", "nifty_500"}
            else Point.model_validate(core["data"][key])
        )
        if p:
            change = f" ({p.change_pct:+.2f}%)" if p.change_pct is not None else ""
            india.append(f"{marker(p.change_pct)} {name} {p.value:,.0f}{change}")
    vix = points.get("vix") or points.get("vix_provisional")
    if vix:
        india.append(f"• {LABELS[vix.metric]} {vix.value:.2f}")
    for key in ("fii", "dii"):
        if p := points.get(key):
            side = "buying" if p.value > 0 else "selling" if p.value < 0 else "flat"
            india.append(f"• {key.upper()} net {side}: ₹{abs(p.value):,.2f} Cr")
    if (
        "advances" in points
        and "declines" in points
        and points["advances"].label == points["declines"].label == "Nifty 500"
        and points["advances"].value + points["declines"].value <= 500
    ):
        india.append(
            f"• Nifty 500 breadth: {points['advances'].value:,} advances / {points['declines'].value:,} declines"
        )
    blocks.append("\n".join(india))
    for key in ("gift_level", "gift_premium"):
        if p := points.get(key):
            value = f"{p.value:,.0f}" if key == "gift_level" else f"{p.value:+,.0f} pts vs spot"
            blocks.append(f"GIFT Nifty {value} · {p.as_of.astimezone(IST):%H:%M} IST")
    if markets:
        blocks.append(
            "🌍 Global Market Pulse\n"
            + "\n".join(
                f"{marker(p.change_pct)} {line}" for p, line in zip(markets, quotes, strict=True)
            )
        )

    def movement(p):
        return f" ({p.change_pct:+.2f}%)" if p.change_pct is not None else ""

    macro = [
        f"• {LABELS[k]}: {p.value:,.2f}{movement(p)} · {p.as_of.astimezone(IST):%d %b %H:%M} IST"
        for k in ("usd_inr", "brent", "gold_usd", "gold_inr", "us10y", "repo_rate")
        if (p := points.get(k))
    ]
    if macro:
        blocks.append("💰 Currency, commodities & rates\n" + "\n".join(macro))
    rotation = ["📊 India Sector Watch · selected previous-session moves"]
    for label, group in (
        ("🟢 Leaders", [p for p in sectors if p.change_pct > 0]),
        ("🔴 Laggards", [p for p in reversed(sectors) if p.change_pct < 0]),
    ):
        if group:
            rotation.append(
                label + ":\n" + "\n".join(f"• {p.label} {p.change_pct:+.2f}%" for p in group[:5])
            )
    if len(rotation) > 1:
        blocks.append("\n".join(rotation))
    triggers = []
    if "india_eu_trade_deal" in points:
        triggers.append("India–EU trade agreement announced")
    if oil:
        triggers.append(f"Brent {oil:+.2f}% · watch import costs")
    weak = [p.label for p in sectors if p.change_pct < 0 and p.label in {"Bank", "PSU Bank", "IT"}]
    if weak:
        triggers.append("Watch for a recovery in " + " and ".join(weak))
    if events or triggers:
        blocks.append(
            "⚡ Key market triggers\n"
            + "\n".join(
                [f"• {t}" for t in triggers]
                + [f"• {EVENTS[e.code]} · {e.occurs_at.astimezone(IST):%H:%M} IST" for e in events]
            )
        )
    bias = "No clear opening signal."
    if cue and cue.value:
        bias = "GIFT trades above spot." if cue.value > 0 else "GIFT trades below spot."
        if (cue.value > 0 and down > up) or (cue.value < 0 and up > down):
            bias += (
                " Most tracked global moves point the other way."
                if max(up, down) * 2 > len(changes)
                else " Global cues are mixed."
            )
    if cue or changes:
        blocks.append(f"🎯 Market Outlook\n{bias} Look for breadth to confirm the opening move.")
    if vix:
        spot = Decimal(core["data"]["nifty"]["value"])
        move = spot * vix.value / 100 / Decimal(252).sqrt()
        inner, outer = move / 2, move * Decimal("0.61")
        blocks.append(
            f"📐 NIFTY EXPECTED MOVEMENT\nMethod: {LABELS[vix.metric]} only · ±{move:,.0f} points\nInitial expansion: {inner:,.0f}–{outer:,.0f} points\n"
            f"Upper 2: {spot + move:,.0f}\nUpper 1: {spot + inner:,.0f}–{spot + outer:,.0f}\n"
            f"Previous close: {spot:,.0f}\n"
            f"Lower 1: {spot - outer:,.0f}–{spot - inner:,.0f}\nLower 2: {spot - move:,.0f}\n"
            "Estimate: close × (India VIX / 100) ÷ √252. Inner zones show 50–61% of the move. "
            "These are reference levels, not targets or a directional forecast."
        )
    blocks.append("#StockMarket #Nifty #MarketUpdate")
    return "\n\n".join(blocks), bias


def build(evidence, now):
    from packages.shared.x_publishing import weighted_length

    core, points, sectors, events, warnings = validated(evidence, now)
    globals_ = [
        points[k] for k in ("dow", "nasdaq", "sp500", "nikkei", "hang_seng", "kospi") if k in points
    ]
    if (
        not globals_
        and not any("duplicate observations" in w for w in warnings)
        and core["data"].get("global_cue")
    ):
        globals_ = [Point.model_validate(core["data"]["global_cue"])]
    if evidence.get("morning_format") != "morning-premium-v1" and (
        not globals_ or len(sectors) < 2
    ):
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
    if premium and any(
        k in points
        for k in ("vix", "vix_provisional", "india_eu_trade_deal", "gift_premium", "gold_inr")
    ):
        count = 4
    if v2 and not premium and count != 4:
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
    elif globals_ and globals_[0].change_pct is not None:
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
    source = "Verified OpenAI brief"
    if premium:
        text, bias = premium_post(core, points, globals_, global_lines, sectors, events, day)
        if evidence.get("select_market_source"):
            from packages.providers.market_share import matches_verified

            candidate = (evidence.get("share_preview") or {}).get("text")
            if matches_verified(candidate, text):
                text = candidate
                source = "ChatGPT Premium"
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
        "market_source": source,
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
