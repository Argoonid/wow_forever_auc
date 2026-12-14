import asyncio
import os
import ssl
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import pyarrow.parquet as pq
from dotenv import load_dotenv
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

BANNED_INDEXES = {
    "idx_market_ticks_item_ts",
    "ix_market_ticks_item_id",
    "idx_market_ticks_snapshot_id",
    "ix_market_ticks_snapshot_id",
    "ix_tick_item_season",
    "ix_market_ticks_snap_item",
}

EXPECTED_PARQUET_COLS = {
    "id", "snapshot_id", "snapshot_ts", "day_of_week", "hour_of_day", "source",
    "item_id", "min_buyout", "entry_price", "wall_price", "market_value",
    "quantity", "num_auctions", "cheap_qty", "gap_qty", "book_p25_price",
    "est_sold_qty", "est_sold_vwap",
}


def _build_async_engine(raw_url: str) -> AsyncEngine:
    parts = urlsplit(raw_url.strip())
    query_pairs = dict(parse_qsl(parts.query, keep_blank_values=True))
    sslmode = query_pairs.pop("sslmode", None)
    query_pairs.pop("channel_binding", None)
    clean_url = urlunsplit(("postgresql+asyncpg", parts.netloc, parts.path, urlencode(query_pairs), ""))
    connect_args: dict[str, object] = {"timeout": 30}
    if sslmode in {"require", "verify-ca", "verify-full"} or "neon.tech" in parts.netloc:
        connect_args["ssl"] = ssl.create_default_context()
    return create_async_engine(clean_url, pool_pre_ping=True, connect_args=connect_args)


async def run_checks(db_url: str, lake_dir: Path) -> int:
    failures: list[str] = []
    warnings: list[str] = []
    engine = _build_async_engine(db_url)

    try:
        async with engine.connect() as conn:
            # 1. Индексы market_ticks (проверка, что дубли не воскресли)
            idx_rows = (
                await conn.execute(
                    text("""
                        SELECT indexname, indexdef
                        FROM pg_indexes
                        WHERE schemaname = 'public' AND tablename = 'market_ticks'
                        ORDER BY indexname
                    """)
                )
            ).all()
            idx_map = {r[0]: r[1] for r in idx_rows}
            resurrected = sorted(BANNED_INDEXES & set(idx_map))
            has_unique = (
                "uq_market_ticks_snap_item" in idx_map
                and "UNIQUE INDEX" in idx_map["uq_market_ticks_snap_item"].upper()
            )
            if resurrected:
                failures.append(f"Воскресли удалённые индексы: {resurrected} (проверь database.py)")
            if not has_unique:
                failures.append("Отсутствует UNIQUE индекс uq_market_ticks_snap_item")
            print(f"[1/5] Индексы market_ticks: {len(idx_map)} шт. | UNIQUE={has_unique} | Лишних={len(resurrected)}")

            # 2. Вес БД и таблицы
            sizes = (
                await conn.execute(
                    text("""
                        SELECT
                            pg_database_size(current_database()) AS db_b,
                            pg_relation_size('public.market_ticks') AS data_b,
                            pg_indexes_size('public.market_ticks') AS idx_b,
                            pg_total_relation_size('public.market_ticks') AS total_b
                    """)
                )
            ).one()
            db_mb = sizes[0] / (1024 * 1024)
            data_mb = sizes[1] / (1024 * 1024)
            idx_mb = sizes[2] / (1024 * 1024)
            tot_mb = sizes[3] / (1024 * 1024)
            if db_mb > 420:
                warnings.append(f"БД Neon близка к лимиту: {db_mb:.1f} / 512 МБ")
            print(f"[2/5] Neon: вся БД {db_mb:.1f}/512 МБ | market_ticks {tot_mb:.1f} МБ (data {data_mb:.1f} + idx {idx_mb:.1f})")

            # 3. Свежесть коллектора
            last_run = (
                await conn.execute(
                    text("""
                        SELECT id, source, snapshot_ts, tracked_items_count
                        FROM public.snapshot_runs
                        ORDER BY snapshot_ts DESC
                        LIMIT 1
                    """)
                )
            ).one_or_none()
            if not last_run:
                failures.append("Таблица snapshot_runs пуста")
            else:
                ts = last_run[2]
                ts_utc = ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts.astimezone(timezone.utc)
                age_min = (datetime.now(timezone.utc) - ts_utc).total_seconds() / 60.0
                if age_min > 90:
                    warnings.append(f"Последний срез старше 90 мин ({age_min:.0f} мин)")
                print(
                    f"[3/5] Свежесть: snapshot_id={last_run[0]} ({last_run[1]}), "
                    f"возраст {age_min:.0f} мин, позиций={last_run[3]}"
                )

            # 4. Дни в горячем Neon
            neon_day_rows = (
                await conn.execute(
                    text("""
                        SELECT (snapshot_ts AT TIME ZONE 'UTC')::date AS dt, COUNT(*)::bigint
                        FROM public.market_ticks
                        GROUP BY 1
                        ORDER BY 1
                    """)
                )
            ).all()
            neon_days = {r[0]: int(r[1]) for r in neon_day_rows}

            # Телеметрия для Этапа 3 (пул предметов)
            meta_stats = (
                await conn.execute(
                    text("""
                        SELECT
                            COUNT(*) AS total,
                            COUNT(*) FILTER (WHERE is_active_pool) AS active_pool,
                            COUNT(*) FILTER (WHERE is_hidden) AS hidden,
                            COUNT(*) FILTER (WHERE NOT meta_resolved) AS unresolved
                        FROM public.items_meta
                    """)
                )
            ).one()

        # 4. Проверка холодного Parquet Lake
        lake_root = lake_dir / "data" / "market_ticks"
        parquet_files = sorted(lake_root.glob("dt=*/market_ticks.parquet"))
        lake_days: dict[date, int] = {}
        lake_bytes = 0
        dup_files = 0

        if not parquet_files:
            failures.append(f"В {lake_root} не найдено ни одного .parquet файла")
        else:
            for p in parquet_files:
                dt_str = p.parent.name.removeprefix("dt=")
                dt_val = date.fromisoformat(dt_str)
                tbl = pq.read_table(p, columns=["snapshot_id", "item_id"])
                schema_cols = set(pq.read_schema(p).names)
                if schema_cols != EXPECTED_PARQUET_COLS:
                    failures.append(f"Несовпадение схемы в {p.name}: {schema_cols ^ EXPECTED_PARQUET_COLS}")
                n_rows = tbl.num_rows
                if n_rows <= 0:
                    failures.append(f"Пустой Parquet файл: {p}")
                keys = set(zip(tbl["snapshot_id"].to_pylist(), tbl["item_id"].to_pylist()))
                if len(keys) != n_rows:
                    dup_files += 1
                    failures.append(f"Дубли (snapshot_id, item_id) в {dt_str}: {n_rows - len(keys)}")
                lake_days[dt_val] = n_rows
                lake_bytes += p.stat().st_size

        print(
            f"[4/5] Parquet Lake: {len(lake_days)} дн., {sum(lake_days.values()):,} строк, "
            f"{lake_bytes / (1024 * 1024):.2f} МБ | дублей={dup_files}"
        )

        # 5. Стык Hot (Neon) <-> Cold (Lake)
        overlap = sorted(set(lake_days) & set(neon_days))
        if overlap:
            warnings.append(f"Пересечение дат между Lake и Neon: {[d.isoformat() for d in overlap]}")
        all_days = sorted(set(lake_days) | set(neon_days))
        gaps = [
            (all_days[i - 1], all_days[i])
            for i in range(1, len(all_days))
            if (all_days[i] - all_days[i - 1]).days > 1
        ]
        if gaps:
            warnings.append(f"Пропуски календарных дней: {[(a.isoformat(), b.isoformat()) for a, b in gaps]}")
        print(
            f"[5/5] Стык Hot/Cold: Lake [{min(lake_days) if lake_days else '-'}..{max(lake_days) if lake_days else '-'}] | "
            f"Neon [{min(neon_days) if neon_days else '-'}..{max(neon_days) if neon_days else '-'}] | "
            f"пересечений={len(overlap)}, дыр={len(gaps)}"
        )

        # Сводка для старта Этапа 3
        avg_neon_day = (
            sum(neon_days.values()) / max(1, len(neon_days))
            if neon_days
            else 0.0
        )
        print(
            f"\n[Этап 3 — база] items_meta: всего={meta_stats[0]}, active_pool={meta_stats[1]}, "
            f"hidden={meta_stats[2]}, unresolved={meta_stats[3]} | сейчас в Neon ~{avg_neon_day:,.0f} строк/день"
        )
    finally:
        await engine.dispose()

    print("\n--- ИТОГ ---")
    for w in warnings:
        print(f"WARN: {w}")
    for f in failures:
        print(f"FAIL: {f}")
    if not failures:
        print("OK: Этапы 1 и 2 работают штатно.")
        return 0
    return 1


def main() -> None:
    load_dotenv()
    db_url = os.getenv("MARKET_DATABASE_URL", "")
    lake_dir = Path(os.getenv("LAKE_REPO_DIR", "../wow-forever-market-lake")).resolve()
    if not db_url:
        print("FAIL: MARKET_DATABASE_URL не задан в .env")
        sys.exit(1)
    sys.exit(asyncio.run(run_checks(db_url, lake_dir)))


if __name__ == "__main__":
    main()