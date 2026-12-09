"""Daily bounded X reads; unavailable metrics remain null, never invented zeros."""

from datetime import timedelta

from sqlalchemy import select

from packages.database import models as m
from packages.providers import x_api
from packages.shared.x_publishing import IST, account


def number(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def extract(item):
    public, private = item.get("public_metrics", {}), item.get("non_public_metrics", {})
    impressions = number(public.get("impression_count"))
    engagements = number(private.get("engagements"))
    return {
        "impressions": impressions,
        "bookmarks": number(public.get("bookmark_count")),
        "engagements": engagements,
        "engagement_rate": round(100 * engagements / impressions, 4)
        if impressions and engagements is not None
        else None,
        "profile_clicks": number(private.get("user_profile_clicks")),
        "profile_visits": None,
        **{
            k: number(public.get(k))
            for k in ("like_count", "reply_count", "retweet_count", "quote_count")
        },
    }


async def collect(db):
    day = m.now().astimezone(IST).date()
    if await db.scalar(
        select(m.Audit.id).where(
            m.Audit.action == "x.metrics_started", m.Audit.entity_id == str(day)
        )
    ):
        return {"status": "ALREADY_COLLECTED"}
    a = await account(db)
    if not a.tokens or not a.user_id:
        return {"status": "NOT_CONNECTED"}
    candidates = (
        await db.scalars(
            select(m.XPost)
            .where(
                m.XPost.kind == "MARKET_DAILY",
                m.XPost.status == "PUBLISHED",
                m.XPost.trading_date >= day - timedelta(days=28),
            )
            .order_by(m.XPost.trading_date.desc())
        )
    ).all()
    roots = [
        r
        for r in candidates
        if r.evidence.get("morning_format")
        in {"morning-v1", "morning-v2", "morning-single-v1", "morning-premium-v1"}
        and not r.evidence.get("thread_parent")
    ][:30]
    if not roots:
        return {"status": "NO_ROOTS"}
    db.add(m.Audit(action="x.metrics_started", entity_id=str(day), changes={"roots": len(roots)}))
    await db.commit()  # A crash cannot repeat billable reads silently.
    metrics, followers, failure = {}, None, None
    try:
        token = await x_api.access_token(db, a)
        headers = {"Authorization": "Bearer " + token}
        params = {
            "ids": ",".join(r.post_id for r in roots),
            "tweet.fields": "public_metrics,non_public_metrics",
        }
        try:
            response = await x_api.request("GET", "/2/tweets", headers=headers, params=params)
        except x_api.XError as exc:
            if exc.status not in (400, 403):
                raise
            params["tweet.fields"] = "public_metrics"
            response = await x_api.request("GET", "/2/tweets", headers=headers, params=params)
        metrics = {item["id"]: extract(item) for item in response.get("data", [])}
        user = await x_api.request(
            "GET",
            "/2/users/" + a.user_id,
            headers=headers,
            params={"user.fields": "public_metrics"},
        )
        followers = number(user.get("data", {}).get("public_metrics", {}).get("followers_count"))
    except x_api.XError as exc:
        failure = exc.code
    for root in roots:
        db.add(
            m.XMetricSnapshot(
                root_id=root.id,
                observed_date=day,
                metrics={
                    **metrics.get(root.post_id, {}),
                    "followers": followers,
                    "error": failure
                    or (None if root.post_id in metrics else "METRICS_UNAVAILABLE"),
                },
            )
        )
    await db.commit()
    return {"status": "PARTIAL" if failure else "COLLECTED", "roots": len(roots), "error": failure}


async def summary(db):
    posts = (
        await db.scalars(
            select(m.XPost).where(m.XPost.kind == "MARKET_DAILY").order_by(m.XPost.trading_date)
        )
    ).all()
    roots = [
        p
        for p in posts
        if p.evidence.get("morning_format")
        in {"morning-v1", "morning-v2", "morning-single-v1", "morning-premium-v1"}
        and not p.evidence.get("thread_parent")
    ]
    active_format = roots[-1].evidence["morning_format"] if roots else "morning-premium-v1"
    roots = [r for r in roots if r.evidence["morning_format"] == active_format]
    root_ids = {r.id for r in roots}
    snapshots = (
        await db.scalars(select(m.XMetricSnapshot).order_by(m.XMetricSnapshot.observed_date))
    ).all()
    snapshots = [s for s in snapshots if s.root_id in root_ids]
    latest = {s.root_id: s for s in snapshots}
    followers = [
        s.metrics["followers"] for s in snapshots if s.metrics.get("followers") is not None
    ]
    complete_dates, rows = set(), []
    for root in roots:
        parts = sorted(
            [p for p in posts if p.id == root.id or p.evidence.get("thread_root") == root.id],
            key=lambda p: p.evidence.get("thread_index", 0),
        )
        expected = len(root.evidence.get("thread_parts", []))
        complete = (
            expected > 0 and len(parts) == expected and all(p.status == "PUBLISHED" for p in parts)
        )
        if complete:
            complete_dates.add(root.trading_date)
        state = (
            "PUBLISHED"
            if complete
            else "PARTIAL"
            if any(p.status == "PUBLISHED" for p in parts)
            else root.status
        )
        rows.append(
            {
                "root_id": root.id,
                "date": str(root.trading_date),
                "status": state,
                "post_id": root.post_id,
                "parts_published": sum(p.status == "PUBLISHED" for p in parts),
                "expected_parts": expected,
                "metrics": latest[root.id].metrics if root.id in latest else None,
            }
        )
    sessions = len(complete_dates)
    measured = [r["metrics"] for r in rows if r["status"] == "PUBLISHED" and r["metrics"]]
    measured = [
        v
        for v in measured
        if any(v.get(key) is not None for key in ("impressions", "bookmarks", "engagements"))
    ]
    paired = [v for v in measured if v.get("impressions") and v.get("engagements") is not None]
    total_impressions = sum(v["impressions"] for v in paired)

    def available_sum(key):
        values = [v[key] for v in measured if v.get(key) is not None]
        return sum(values) if values else None

    evaluation = (
        {
            "reports_with_metrics": len(measured),
            "root_impressions": available_sum("impressions"),
            "bookmarks": available_sum("bookmarks"),
            "weighted_engagement_rate": round(
                100 * sum(v["engagements"] for v in paired) / total_impressions, 4
            )
            if total_impressions
            else None,
            "instruction": "Review reach, bookmarks and engagement coverage before proposing a format change; no automatic format change.",
        }
        if sessions >= 30
        else None
    )
    return {
        "format_version": active_format,
        "completed_sessions": sessions,
        "evaluation_after": 30,
        "evaluation_status": "READY_FOR_REVIEW" if sessions >= 30 else "COLLECTING",
        "evaluation": evaluation,
        "follower_growth": followers[-1] - followers[0] if len(followers) > 1 else None,
        "attribution_note": "Follower growth is account-wide; profile clicks are not total profile visits. Missing metrics are unavailable.",
        "reports": rows[-30:],
    }
