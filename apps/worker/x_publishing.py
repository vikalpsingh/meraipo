"""Separate X draft and durable publish tasks; no network retries for posts."""

import asyncio
import logging
from datetime import datetime, timedelta

from sqlalchemy import select

from apps.worker.tasks import celery
from packages.database import models as m
from packages.database.session import Session, engine
from packages.providers.x_api import XError
from packages.shared import x_publishing as service
from packages.shared.config import settings

logger = logging.getLogger(__name__)


async def tick(generate=False):
    if not settings().x_enabled:
        return {"status": "DISABLED"}
    try:
        async with service.operation_lock():
            async with Session() as db:
                account = await service.account(db)
                if generate:
                    for kind in service.DEFAULT_SCHEDULES:
                        rows = await service.generate_scheduled(db, kind)
                        if rows:
                            logger.info(
                                "x_generation kind=%s id=%s status=%s error=%s",
                                kind,
                                rows[0].id,
                                rows[0].status,
                                rows[0].error_code,
                            )
                            return {"status": "DRAFTED", "kind": kind}
                    return {"status": "NOT_DUE"}
                rows = (
                    await db.scalars(
                        select(m.XPost)
                        .where(m.XPost.status.in_(["QUEUED", "SENDING"]))
                        .where(
                            m.XPost.kind.not_in(
                                [
                                    kind
                                    for kinds in service.TAB_KINDS.values()
                                    for kind in kinds
                                    if service.tab_paused(account, kind)
                                ]
                            )
                        )
                        .order_by(m.XPost.created_at)
                        .limit(50)
                    )
                ).all()
                rows = [
                    r
                    for r in rows
                    if not r.evidence.get("publish_not_before")
                    or datetime.fromisoformat(r.evidence["publish_not_before"]) <= m.now()
                ][:1]
                for row in rows:
                    if row.status == "SENDING":
                        if row.attempted_at and service.utc(row.attempted_at) < m.now() - timedelta(
                            minutes=3
                        ):
                            row.status, row.error_code = (
                                "UNCERTAIN",
                                "WORKER_INTERRUPTED_RECONCILE_ON_X",
                            )
                        continue
                    try:
                        await service.publish(db, row.id)
                        logger.info(
                            "x_publication id=%s status=%s part=%s error=%s",
                            row.id,
                            row.status,
                            row.evidence.get("thread_index", 0),
                            row.error_code,
                        )
                    except XError as exc:
                        logger.warning(
                            "x_publication_failed id=%s code=%s http=%s reference=%s",
                            row.id,
                            exc.code,
                            exc.status,
                            exc.request_id,
                        )
                        row.status, row.error_code = "FAILED", exc.code
                        row.api_status, row.request_id = exc.status, exc.request_id
                await db.commit()
                return {"status": "COMPLETE"}
    except XError as exc:
        return {"status": exc.code}


@celery.task(name="meraipo.x_daily", soft_time_limit=90, time_limit=110)
def daily():
    async def run():
        try:
            return await tick(True)
        finally:
            try:
                await engine.dispose()
            finally:
                from apps.api.cache import client

                await client.aclose()

    return asyncio.run(run())


@celery.task(name="meraipo.x_outbox", soft_time_limit=90, time_limit=110)
def outbox():
    async def run():
        try:
            return await tick()
        finally:
            try:
                await engine.dispose()
            finally:
                from apps.api.cache import client

                await client.aclose()

    return asyncio.run(run())


@celery.task(name="meraipo.x_metrics", soft_time_limit=90, time_limit=110)
def metrics():
    async def run():
        try:
            if not settings().x_enabled:
                return {"status": "DISABLED"}
            from packages.shared.x_metrics import collect

            async with service.operation_lock():
                async with Session() as db:
                    return await collect(db)
        finally:
            try:
                await engine.dispose()
            finally:
                from apps.api.cache import client

                await client.aclose()

    return asyncio.run(run())
