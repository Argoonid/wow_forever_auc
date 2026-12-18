import asyncio
import logging
import os
from datetime import datetime, timezone

from sqlalchemy import desc, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from analyzer import RAID_WATCHLIST_IDS, evaluate_opportunities
from config import STARTER_ACTIVE_POOL, settings
from database import async_session_factory, init_market_db, market_engine
from models import ItemMeta, MarketTick, SnapshotRun
from resolver import resolve_missing_metadata
from sources.blizzard_forever import BlizzardForeverSource

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-7s | %(name)-12s | %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("collect_once")

RAID_WATCH_ID_SET: set[int] = {iid for iid, _ in RAID_WATCHLIST_IDS}
PINNED_IDS: set[int] = set(STARTER_ACTIVE_POOL.keys()) | RAID_WATCH_ID_SET
TICK_INSERT_BATCH_SIZE = 1000


def _is_full_market_mode() -> bool:
    return os.getenv("COLLECT_FULL_MARKET", "true").strip().lower() not in {"0", "false", "no"}


def _should_run_evaluator() -> bool:
    return os.getenv("COLLECT_RUN_EVALUATOR", "false").strip().lower() in {"1", "true", "yes"}


async def run_once() -> None:
    await init_market_db()
    source = BlizzardForeverSource()
    source_name = "blizzard"
    full_market = _is_full_market_mode()

    snapshot_ts, ticks = await source.fetch_market_snapshot()
    if snapshot_ts.tzinfo is None:
        snapshot_ts = snapshot_ts.replace(tzinfo=timezone.utc)

    if not ticks:
        logger.info("Новых тиков от Blizzard не получено — завершаю прогон.")
        return

    async with async_session_factory() as session:
        dup_stmt = select(SnapshotRun).where(
            SnapshotRun.source == source_name,
            SnapshotRun.snapshot_ts == snapshot_ts,
        )
        if (await session.execute(dup_stmt)).scalar_one_or_none():
            logger.info("Срез [%s] уже есть в облачной БД — пропуск.", snapshot_ts.isoformat())
            return

        prev_run = (
            await session.execute(select(SnapshotRun).order_by(desc(SnapshotRun.id)).limit(1))
        ).scalar_one_or_none()

        gap_minutes = None
        is_continuous = True
        if prev_run:
            prev_ts = prev_run.snapshot_ts
            if prev_ts.tzinfo is None:
                prev_ts = prev_ts.replace(tzinfo=timezone.utc)
            gap_minutes = round((snapshot_ts - prev_ts).total_seconds() / 60.0, 1)
            is_continuous = gap_minutes <= settings.MAX_CONTINUOUS_GAP_MINUTES

        if full_market:
            selected_ticks = ticks
        else:
            top_shadow_ids = {
                t.item_id
                for t in sorted(
                    ticks,
                    key=lambda x: (int(x.num_auctions or 0), int(x.entry_price or 0) * int(x.quantity or 0)),
                    reverse=True,
                )[: settings.SHADOW_POOL_LIMIT]
            }
            active_meta_ids = set(
                (await session.execute(select(ItemMeta.item_id).where(ItemMeta.is_active_pool.is_(True))))
                .scalars()
                .all()
            )
            tracked_ids = PINNED_IDS | active_meta_ids | top_shadow_ids
            selected_ticks = [t for t in ticks if t.item_id in tracked_ids]

        # Подстраховка: закреплённые позиции из STARTER / RAID всегда активны в справочнике
        present_pinned = {t.item_id for t in selected_ticks if t.item_id in PINNED_IDS}
        if present_pinned:
            pinned_rows = (
                await session.execute(select(ItemMeta).where(ItemMeta.item_id.in_(present_pinned)))
            ).scalars().all()
            pinned_map = {r.item_id: r for r in pinned_rows}
            for iid in present_pinned:
                meta = pinned_map.get(iid)
                if meta is None:
                    starter = STARTER_ACTIVE_POOL.get(iid)
                    session.add(
                        ItemMeta(
                            item_id=iid,
                            name=starter["name"] if starter else f"Item_{iid}",
                            category=starter["category"] if starter else "raid",
                            max_stack=starter["stack"] if starter else 20,
                            is_active_pool=True,
                        )
                    )
                elif not meta.is_active_pool:
                    meta.is_active_pool = True

        run = SnapshotRun(
            source=source_name,
            snapshot_ts=snapshot_ts,
            gap_minutes=gap_minutes,
            is_continuous=is_continuous,
            tracked_items_count=0,
        )
        session.add(run)
        await session.flush()

        has_v4_cols = hasattr(MarketTick, "cheap_qty")
        dow = snapshot_ts.weekday()
        hod = snapshot_ts.hour

        tick_rows: list[dict] = []
        for t in selected_ticks:
            row = {
                "snapshot_id": run.id,
                "snapshot_ts": snapshot_ts,
                "day_of_week": dow,
                "hour_of_day": hod,
                "source": source_name,
                "item_id": t.item_id,
                "min_buyout": t.min_buyout,
                "entry_price": t.entry_price,
                "wall_price": t.wall_price,
                "market_value": t.market_value,
                "quantity": t.quantity,
                "num_auctions": t.num_auctions,
            }
            if has_v4_cols:
                row.update(
                    cheap_qty=int(getattr(t, "cheap_qty", 0) or 0),
                    gap_qty=int(getattr(t, "gap_qty", 0) or 0),
                    book_p25_price=int(getattr(t, "book_p25_price", 0) or 0),
                    est_sold_qty=int(getattr(t, "est_sold_qty", 0) or 0),
                    est_sold_vwap=int(getattr(t, "est_sold_vwap", 0) or 0),
                )
            tick_rows.append(row)

        inserted_total = 0
        for i in range(0, len(tick_rows), TICK_INSERT_BATCH_SIZE):
            batch = tick_rows[i : i + TICK_INSERT_BATCH_SIZE]
            stmt = pg_insert(MarketTick).values(batch).on_conflict_do_nothing(
                index_elements=["snapshot_id", "item_id"]
            )
            res = await session.execute(stmt)
            inserted_total += int(res.rowcount or 0)

        run.tracked_items_count = inserted_total
        await session.commit()
        snapshot_id = run.id

    logger.info(
        "Срез #%d записан в облако (full_market=%s): %d/%d позиций (разрыв: %s мин).",
        snapshot_id,
        full_market,
        inserted_total,
        len(tick_rows),
        gap_minutes,
    )
    await resolve_missing_metadata(batch_limit=80)
    if _should_run_evaluator():
        await evaluate_opportunities(snapshot_id)
    else:
        logger.info("Скоринг evaluate_opportunities пропущен (COLLECT_RUN_EVALUATOR=false — экономия egress).")


async def main() -> None:
    try:
        await run_once()
    finally:
        await market_engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())