from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Float, Integer, and_, case, cast, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.schema import (
    audio_assets,
    languages,
    playback_events,
    pois,
    ticket_tours,
    tickets,
    tour_pois,
    tours,
)
from app.core.transaction import connection
from app.repositories._ids import parse_uuid

ABANDON_MIN_PLAYS = 5
ATTENTION_LIMIT = 10
EXPIRING_DAYS = 7
_TICKET_KEYS = ("issued", "activated", "valid", "expiring", "expiring_unused", "revoked", "expired")


class SqlAnalyticsRepository:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def insert_events(self, device_id: str, events: list[dict[str, Any]]) -> int:
        """event_id trùng thì bỏ qua; sự kiện trỏ tới điểm hoặc ngôn ngữ không có cũng bỏ qua."""
        if not events:
            return 0
        ids = {parse_uuid(e["poi_id"]) for e in events} - {None}
        rows = []
        async with connection(self._engine, write=True) as conn:
            known = set((await conn.execute(select(pois.c.id).where(pois.c.id.in_(ids)))).scalars())
            langs = set((await conn.execute(select(languages.c.code))).scalars())
            for e in events:
                uid = parse_uuid(e["poi_id"])
                if uid in known and e["lang"] in langs:
                    row = {k: v for k, v in e.items() if k != "poi_id"}
                    rows.append({**row, "poi_id": uid, "device_id": device_id})
            if not rows:
                return 0
            result = await conn.execute(
                insert(playback_events)
                .values(rows)
                .on_conflict_do_nothing(constraint="uq_playback_events_device_event")
            )
        return int(result.rowcount)

    @staticmethod
    def _conditions(
        start: datetime, end: datetime, tour_id: str | None, lang: str | None
    ) -> list[Any]:
        p = playback_events
        conds = [p.c.ts >= start, p.c.ts < end]
        if lang:
            conds.append(p.c.lang == lang)
        if tour_id:
            conds.append(
                p.c.poi_id.in_(
                    select(tour_pois.c.poi_id).where(tour_pois.c.tour_id == parse_uuid(tour_id))
                )
            )
        return conds

    async def totals(
        self, start: datetime, end: datetime, tour_id: str | None, lang: str | None
    ) -> dict[str, Any]:
        """Bốn số tổng của một khoảng thời gian (dùng để so sánh với kỳ trước)."""
        p = playback_events
        plays = func.sum(case((p.c.event == "play", 1), else_=0))
        completes = func.sum(case((p.c.event == "complete", 1), else_=0))
        devices = func.count(func.distinct(case((p.c.event == "play", p.c.device_id))))
        async with connection(self._engine) as conn:
            row = (
                await conn.execute(
                    select(plays, completes, devices).where(
                        *self._conditions(start, end, tour_id, lang)
                    )
                )
            ).one()
        play_count = int(row[0] or 0)
        done = int(row[1] or 0)
        return {
            "plays": play_count,
            "completes": done,
            "devices": int(row[2] or 0),
            "completion_rate": round(done / play_count, 4) if play_count else None,
        }

    async def summary(
        self, start: datetime, end: datetime, tour_id: str | None, lang: str | None, tz: str
    ) -> dict[str, Any]:
        p = playback_events
        conds = self._conditions(start, end, tour_id, lang)
        plays = func.sum(case((p.c.event == "play", 1), else_=0))
        completes = func.sum(case((p.c.event == "complete", 1), else_=0))
        async with connection(self._engine) as conn:
            total = (
                await conn.execute(
                    select(
                        plays,
                        completes,
                        func.count(func.distinct(case((p.c.event == "play", p.c.device_id)))),
                    ).where(*conds)
                )
            ).one()
            top = (
                await conn.execute(
                    select(
                        pois.c.id, pois.c.title, plays.label("plays"), completes.label("completes")
                    )
                    .select_from(p.join(pois, p.c.poi_id == pois.c.id))
                    .where(*conds)
                    .group_by(pois.c.id, pois.c.title)
                    .order_by(plays.desc())
                    .limit(10)
                )
            ).all()
            by_lang = (
                await conn.execute(
                    select(p.c.lang, plays.label("plays")).where(*conds).group_by(p.c.lang)
                )
            ).all()
            # Chia ngày theo múi giờ người xem: ts lưu UTC, ngày ở Việt Nam bắt đầu lúc 17h UTC
            day = func.date(func.timezone(tz, p.c.ts)).label("day")
            by_day = (
                await conn.execute(
                    select(day, plays, completes).where(*conds).group_by(day).order_by(day)
                )
            ).all()
            trigger_rows = (
                await conn.execute(
                    select(p.c.trigger, plays.label("plays"))
                    .where(*conds, p.c.event == "play")
                    .group_by(p.c.trigger)
                )
            ).all()
            hour = func.extract("hour", func.timezone(tz, p.c.ts)).label("hour")
            hour_rows = (
                await conn.execute(
                    select(hour, plays.label("plays"))
                    .where(*conds, p.c.event == "play")
                    .group_by(hour)
                    .order_by(hour)
                )
            ).all()
        play_count = int(total[0] or 0)
        done = int(total[1] or 0)
        return {
            "plays": play_count,
            "completes": done,
            "devices": int(total[2] or 0),
            "completion_rate": round(done / play_count, 4) if play_count else None,
            "top_pois": [
                {"id": str(r[0]), "name": r[1], "plays": int(r[2]), "completes": int(r[3] or 0)}
                for r in top
                if r[2]
            ],
            "by_trigger": [
                {"trigger": r[0] or "unknown", "plays": int(r[1])} for r in trigger_rows
            ],
            "by_hour": [{"hour": int(r[0]), "plays": int(r[1])} for r in hour_rows],
            "by_lang": [{"lang": r[0], "plays": int(r[1])} for r in by_lang],
            "by_day": [
                {"day": r[0], "plays": int(r[1] or 0), "completes": int(r[2] or 0)} for r in by_day
            ],
        }

    async def attention(
        self, start: datetime, end: datetime, tour_id: str | None, lang: str | None
    ) -> dict[str, Any]:
        """Điểm ít được nghe (kể cả 0 lượt) và điểm hay bị nghe dở.

        LEFT JOIN từ `pois` nên điểm không có sự kiện vẫn xuất hiện; điều kiện thời gian và
        ngôn ngữ phải nằm trong ON (đặt ở WHERE sẽ loại mất các điểm 0 lượt).
        """
        p = playback_events
        on = [p.c.poi_id == pois.c.id, p.c.ts >= start, p.c.ts < end]
        if lang:
            on.append(p.c.lang == lang)
        if tour_id:
            scope = select(tour_pois.c.poi_id).where(tour_pois.c.tour_id == parse_uuid(tour_id))
        else:
            scope = (
                select(tour_pois.c.poi_id)
                .join(tours, tours.c.id == tour_pois.c.tour_id)
                .where(tours.c.status == "published")
            )
        plays = func.count(p.c.id).filter(p.c.event == "play")
        completes = func.count(p.c.id).filter(p.c.event == "complete")
        skips = func.count(p.c.id).filter(p.c.event == "skip")
        base = (
            select(
                pois.c.id,
                pois.c.title,
                plays.label("plays"),
                completes.label("completes"),
                skips.label("skips"),
            )
            .select_from(pois.outerjoin(p, and_(*on)))
            .where(pois.c.status == "active", pois.c.id.in_(scope))
            .group_by(pois.c.id, pois.c.title)
        )
        least = base.order_by(plays.asc(), pois.c.title).limit(ATTENTION_LIMIT)
        abandoned = (
            base.having(plays >= ABANDON_MIN_PLAYS)
            .order_by(
                (cast(completes, Float) / func.nullif(plays, 0)).asc(),
                plays.desc(),
                pois.c.title,
            )
            .limit(ATTENTION_LIMIT)
        )
        async with connection(self._engine) as conn:
            least_rows = (await conn.execute(least)).all()
            abandoned_rows = (await conn.execute(abandoned)).all()

        def row(r: Any) -> dict[str, Any]:
            n, done = int(r[2]), int(r[3])
            return {
                "id": str(r[0]),
                "name": r[1],
                "plays": n,
                "completes": done,
                "skips": int(r[4]),
                "completion_rate": round(min(done / n, 1), 4) if n else None,
            }

        return {
            "min_plays": ABANDON_MIN_PLAYS,
            "least_played": [row(r) for r in least_rows],
            "most_abandoned": [row(r) for r in abandoned_rows],
        }

    @staticmethod
    def _ticket_counts(m: Any) -> dict[str, Any]:
        out: dict[str, Any] = {k: int(m[k]) for k in _TICKET_KEYS}
        out["activation_rate"] = (
            round(out["activated"] / out["issued"], 4) if out["issued"] else None
        )
        return out

    async def ticket_stats(self, now: datetime, tour_id: str | None) -> dict[str, Any]:
        """Trạng thái vé hiện tại, không phụ thuộc khoảng ngày đang xem.

        Vé hết hạn không có cột riêng: là vé `active` có `valid_until <= now`.
        """
        t = tickets
        soon = now + timedelta(days=EXPIRING_DAYS)
        live = and_(t.c.status == "active", t.c.valid_until > now)
        counts = [
            func.count(t.c.id).label("issued"),
            func.count(t.c.id).filter(t.c.activated_at.is_not(None)).label("activated"),
            func.count(t.c.id).filter(live).label("valid"),
            func.count(t.c.id).filter(live, t.c.valid_until <= soon).label("expiring"),
            func.count(t.c.id)
            .filter(live, t.c.valid_until <= soon, t.c.activated_at.is_(None))
            .label("expiring_unused"),
            func.count(t.c.id).filter(t.c.status == "revoked").label("revoked"),
            func.count(t.c.id)
            .filter(t.c.status == "active", t.c.valid_until <= now)
            .label("expired"),
        ]
        total_stmt = select(*counts)
        per_tour_stmt = (
            select(tours.c.id, tours.c.name, *counts)
            .select_from(
                ticket_tours.join(t, t.c.id == ticket_tours.c.ticket_id).join(
                    tours, tours.c.id == ticket_tours.c.tour_id
                )
            )
            .group_by(tours.c.id, tours.c.name)
            .order_by(func.count(t.c.id).desc(), tours.c.name)
        )
        if tour_id:
            wanted = parse_uuid(tour_id)
            total_stmt = total_stmt.where(
                t.c.id.in_(select(ticket_tours.c.ticket_id).where(ticket_tours.c.tour_id == wanted))
            )
            per_tour_stmt = per_tour_stmt.where(ticket_tours.c.tour_id == wanted)
        async with connection(self._engine) as conn:
            total = (await conn.execute(total_stmt)).mappings().one()
            rows = (await conn.execute(per_tour_stmt)).mappings().all()
        return {
            "expiring_days": EXPIRING_DAYS,
            **self._ticket_counts(total),
            "by_tour": [
                {"id": str(r["id"]), "name": r["name"], **self._ticket_counts(r)} for r in rows
            ],
        }

    async def skip_stats(
        self, start: datetime, end: datetime, tour_id: str | None, lang: str | None
    ) -> dict[str, Any]:
        """Người nghe bỏ ngang ở đâu: % thời lượng đã nghe tại sự kiện `skip`.

        Thời lượng lấy từ bản audio `ready` mới nhất của (điểm, ngôn ngữ). Sự kiện thiếu
        `position_ms` hoặc điểm chưa có thời lượng thì bỏ qua.
        """
        p = playback_events
        a = audio_assets
        duration = (
            select(a.c.duration_ms)
            .where(
                a.c.poi_id == p.c.poi_id,
                a.c.lang == p.c.lang,
                a.c.status == "ready",
                a.c.duration_ms > 0,
            )
            .order_by(a.c.updated_at.desc())
            .limit(1)
            .scalar_subquery()
        )
        skips = (
            select(p.c.poi_id, (cast(p.c.position_ms, Float) / duration).label("ratio"))
            .where(
                *self._conditions(start, end, tour_id, lang),
                p.c.event == "skip",
                p.c.position_ms.is_not(None),
            )
            .subquery("skips")
        )
        # Không clamp trong subquery: LEAST của Postgres bỏ qua NULL nên sẽ biến "không có
        # thời lượng" thành 100%
        known = skips.c.ratio.is_not(None)
        bucket = cast(func.least(func.floor(skips.c.ratio * 10), 9), Integer).label("bucket")
        n = func.count()
        async with connection(self._engine) as conn:
            hist = (await conn.execute(select(bucket, n).where(known).group_by(bucket))).all()
            by_poi = (
                await conn.execute(
                    select(
                        pois.c.id,
                        pois.c.title,
                        n.label("skips"),
                        func.avg(func.least(skips.c.ratio, 1.0)).label("avg_ratio"),
                    )
                    .select_from(skips.join(pois, pois.c.id == skips.c.poi_id))
                    .where(known)
                    .group_by(pois.c.id, pois.c.title)
                    .order_by(n.desc(), pois.c.title)
                    .limit(ATTENTION_LIMIT)
                )
            ).all()
        counts = {int(r[0]): int(r[1]) for r in hist}
        buckets = [counts.get(i, 0) for i in range(10)]
        return {
            "total": sum(buckets),
            "buckets": buckets,
            "by_poi": [
                {
                    "id": str(r[0]),
                    "name": r[1],
                    "skips": int(r[2]),
                    "avg_position": round(float(r[3]), 4),
                }
                for r in by_poi
            ],
        }
