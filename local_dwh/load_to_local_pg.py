import argparse
import csv
import io
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg2
import pyarrow.parquet as pq
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
LOCAL_DWH_DIR = Path(__file__).resolve().parent
DEFAULT_LAKE_DIR = (ROOT_DIR.parent / "wow-forever-market-lake" / "data" / "market_ticks").resolve()

PARQUET_COLS = [
    "id",
    "snapshot_id",
    "snapshot_ts",
    "day_of_week",
    "hour_of_day",
    "source",
    "item_id",
    "min_buyout",
    "entry_price",
    "wall_price",
    "market_value",
    "quantity",
    "num_auctions",
    "cheap_qty",
    "gap_qty",
    "book_p25_price",
    "est_sold_qty",
    "est_sold_vwap",
]

FALLBACK_CATEGORIES = (
    "herbs",
    "ores_bars",
    "enchanting",
    "consumables",
    "leather_cloth",
    "reagents",
    "equipment",
)


def _load_local_env() -> dict[str, str]:
    env_file = LOCAL_DWH_DIR / ".env"
    if env_file.is_file():
        load_dotenv(env_file, override=False)
    return {
        "host": os.getenv("LOCAL_PG_HOST", "127.0.0.1"),
        "port": os.getenv("LOCAL_PG_PORT", "5434"),
        "user": os.getenv("POSTGRES_USER", "wow_dwh"),
        "password": os.getenv("POSTGRES_PASSWORD", "wow_dwh_local"),
        "dbname": os.getenv("POSTGRES_DB", "wow_forever_dwh"),
    }


def _load_starter_pool() -> dict[int, dict]:
    if str(ROOT_DIR) not in sys.path:
        sys.path.insert(0, str(ROOT_DIR))
    try:
        from config import STARTER_ACTIVE_POOL  # type: ignore

        return {int(k): v for k, v in STARTER_ACTIVE_POOL.items()}
    except Exception:
        return {}


def _read_sqlite_refs() -> tuple[dict[int, dict], list[dict]]:
    """Опционально забирает имена предметов и signal_calls из локальной SQLite, если она есть в корне."""
    meta_by_id: dict[int, dict] = {}
    calls: list[dict] = []

    candidates = [ROOT_DIR / "forever_ah.db", *sorted(ROOT_DIR.glob("*.db"))]
    db_path = next((p for p in candidates if p.is_file()), None)
    if not db_path:
        return meta_by_id, calls

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "items_meta" in tables:
            for row in conn.execute("SELECT * FROM items_meta"):
                d = dict(row)
                iid = int(d["item_id"])
                meta_by_id[iid] = d
        if "signal_calls" in tables:
            for row in conn.execute("SELECT * FROM signal_calls WHERE snapshot_id >= 81"):
                calls.append(dict(row))
    except Exception as exc:
        print(f"[WARN] Не удалось прочитать локальную SQLite ({db_path.name}): {exc}")
    finally:
        conn.close()

    return meta_by_id, calls


def _fmt_ts(val: object) -> str:
    if isinstance(val, datetime):
        dt = val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    return str(val)


def _copy_parquet_into_public(cur, lake_dir: Path) -> int:
    files = sorted(lake_dir.glob("dt=*/market_ticks.parquet"))
    if not files:
        raise FileNotFoundError(f"В {lake_dir} не найдено ни одного файла dt=*/market_ticks.parquet")

    copy_sql = f"COPY public.market_ticks ({', '.join(PARQUET_COLS)}) FROM STDIN WITH (FORMAT csv, NULL '')"
    total_rows = 0
    t0 = time.perf_counter()

    for p in files:
        tbl = pq.read_table(p, columns=PARQUET_COLS)
        cols = tbl.to_pydict()
        n = tbl.num_rows
        if n == 0:
            continue

        buf = io.StringIO()
        writer = csv.writer(buf)
        for i in range(n):
            wall = cols["wall_price"][i]
            writer.writerow(
                [
                    int(cols["id"][i]),
                    int(cols["snapshot_id"][i]),
                    _fmt_ts(cols["snapshot_ts"][i]),
                    int(cols["day_of_week"][i] or 0),
                    int(cols["hour_of_day"][i] or 0),
                    str(cols["source"][i] or "blizzard"),
                    int(cols["item_id"][i]),
                    int(cols["min_buyout"][i] or 0),
                    int(cols["entry_price"][i] or 0),
                    "" if wall is None else int(wall),
                    int(cols["market_value"][i] or 0),
                    int(cols["quantity"][i] or 0),
                    int(cols["num_auctions"][i] or 0),
                    int(cols["cheap_qty"][i] or 0),
                    int(cols["gap_qty"][i] or 0),
                    int(cols["book_p25_price"][i] or 0),
                    int(cols["est_sold_qty"][i] or 0),
                    int(cols["est_sold_vwap"][i] or 0),
                ]
            )
        buf.seek(0)
        cur.copy_expert(copy_sql, buf)
        total_rows += n

    print(f"[1/6] COPY из {len(files)} Parquet файлов -> public.market_ticks: {total_rows:,} строк за {time.perf_counter() - t0:.2f}s")
    return total_rows


def _populate_public_refs(cur) -> None:
    t0 = time.perf_counter()

    # 1. Восстанавливаем snapshot_runs напрямую из тиков
    cur.execute(
        """
        WITH per_snap AS (
            SELECT
                snapshot_id AS id,
                MIN(source) AS source,
                MIN(snapshot_ts) AS snapshot_ts,
                COUNT(*)::integer AS tracked_items_count
            FROM public.market_ticks
            GROUP BY snapshot_id
        ),
        with_gap AS (
            SELECT
                id,
                source,
                snapshot_ts,
                ROUND(
                    EXTRACT(EPOCH FROM (snapshot_ts - LAG(snapshot_ts) OVER (ORDER BY snapshot_ts, id))) / 60.0,
                    1
                )::double precision AS gap_minutes,
                tracked_items_count
            FROM per_snap
        )
        INSERT INTO public.snapshot_runs (id, source, snapshot_ts, gap_minutes, is_continuous, tracked_items_count)
        SELECT
            id,
            source,
            snapshot_ts,
            gap_minutes,
            COALESCE(gap_minutes IS NULL OR gap_minutes <= 150.0, TRUE),
            tracked_items_count
        FROM with_gap
        ORDER BY id;
        """
    )

    # 2. Собираем items_meta (SQLite + STARTER_ACTIVE_POOL + уникальные item_id из Lake)
    cur.execute("SELECT DISTINCT item_id FROM public.market_ticks ORDER BY item_id")
    lake_item_ids = [int(r[0]) for r in cur.fetchall()]

    sqlite_meta, sqlite_calls = _read_sqlite_refs()
    starter_pool = _load_starter_pool()
    all_item_ids = sorted(set(lake_item_ids) | set(sqlite_meta.keys()) | set(starter_pool.keys()))
    now_iso = datetime.now(timezone.utc).isoformat()

    buf = io.StringIO()
    writer = csv.writer(buf)
    for iid in all_item_ids:
        sm = sqlite_meta.get(iid, {})
        sp = starter_pool.get(iid, {})

        raw_name = sm.get("name") or sp.get("name") or f"Item_{iid}"
        raw_cat = str(sm.get("category") or sp.get("category") or "").strip()
        if not raw_cat or raw_cat == "shadow":
            raw_cat = FALLBACK_CATEGORIES[iid % len(FALLBACK_CATEGORIES)]

        updated_raw = sm.get("updated_at")
        updated_iso = str(updated_raw) if updated_raw else now_iso

        writer.writerow(
            [
                iid,
                str(raw_name)[:255],
                str(sm.get("icon_name") or "inv_misc_questionmark")[:255],
                raw_cat[:32],
                int(sm.get("max_stack") or sp.get("stack") or 20),
                int(sm.get("vendor_sell_price") or 0),
                int(sm.get("tsm_market_value") or 0),
                int(sm.get("tsm_historical_value") or 0),
                float(sm.get("tsm_sale_rate") or 0.0),
                bool(sm.get("is_active_pool", True)),
                bool(sm.get("is_hidden", False)),
                float(sm.get("velocity_score") or 25.0),
                bool(sm.get("meta_resolved", bool(sp or sm.get("name")))),
                updated_iso,
            ]
        )

    buf.seek(0)
    cur.copy_expert(
        """
        COPY public.items_meta (
            item_id, name, icon_name, category, max_stack, vendor_sell_price,
            tsm_market_value, tsm_historical_value, tsm_sale_rate,
            is_active_pool, is_hidden, velocity_score, meta_resolved, updated_at
        ) FROM STDIN WITH (FORMAT csv, NULL '')
        """,
        buf,
    )

    # 3. Заполняем signal_calls (из SQLite, если валидные, иначе реалистичный срез из тиков для dbt)
    valid_statuses = {"pending", "hit", "partial", "missed"}
    inserted_calls = 0
    if sqlite_calls:
        c_buf = io.StringIO()
        c_writer = csv.writer(c_buf)
        for idx, c in enumerate(sqlite_calls, start=1):
            st = str(c.get("status") or "pending").lower()
            if st not in valid_statuses:
                st = "pending"
            raw_metrics = c.get("metrics")
            if isinstance(raw_metrics, str):
                metrics_str = raw_metrics if raw_metrics.strip().startswith("{") else "{}"
            elif isinstance(raw_metrics, dict):
                metrics_str = json.dumps(raw_metrics)
            else:
                metrics_str = "{}"
            c_writer.writerow(
                [
                    int(c.get("id") or idx),
                    int(c["snapshot_id"]),
                    str(c.get("called_at") or now_iso),
                    int(c["item_id"]),
                    str(c.get("tag") or "DIP")[:32],
                    str(c.get("reason") or "imported from sqlite")[:500],
                    str(c.get("model_version") or "v4.0")[:32],
                    st,
                    int(c.get("buy_price_copper") or 100),
                    int(c.get("predicted_sell_copper") or 120),
                    int(c.get("local_median_copper") or 120),
                    int(c.get("max_observed_copper") or 120),
                    int(c.get("predicted_profit_copper") or 15),
                    float(c.get("predicted_roi") or 15.0),
                    float(c.get("actual_roi") or 0.0),
                    float(c.get("z_score") or -1.8),
                    int(c.get("recommended_qty") or 10),
                    metrics_str,
                    "" if not c.get("resolved_at") else str(c["resolved_at"]),
                ]
            )
            inserted_calls += 1
        c_buf.seek(0)
        cur.copy_expert(
            """
            COPY public.signal_calls (
                id, snapshot_id, called_at, item_id, tag, reason, model_version, status,
                buy_price_copper, predicted_sell_copper, local_median_copper, max_observed_copper,
                predicted_profit_copper, predicted_roi, actual_roi, z_score, recommended_qty,
                metrics, resolved_at
            ) FROM STDIN WITH (FORMAT csv, NULL '')
            """,
            c_buf,
        )
    else:
        cur.execute(
            """
            WITH sample_ticks AS (
                SELECT
                    ROW_NUMBER() OVER (ORDER BY snapshot_id, item_id) AS call_id,
                    snapshot_id,
                    snapshot_ts,
                    item_id,
                    entry_price,
                    COALESCE(NULLIF(wall_price, 0), ROUND(entry_price * 1.18)::bigint) AS target_price,
                    cheap_qty,
                    gap_qty,
                    est_sold_qty
                FROM public.market_ticks
                WHERE source = 'blizzard'
                  AND snapshot_id >= 81
                  AND entry_price >= 500
                  AND num_auctions >= 6
                ORDER BY snapshot_id DESC, est_sold_qty DESC, item_id
                LIMIT 250
            )
            INSERT INTO public.signal_calls (
                id, snapshot_id, called_at, item_id, tag, reason, model_version, status,
                buy_price_copper, predicted_sell_copper, local_median_copper, max_observed_copper,
                predicted_profit_copper, predicted_roi, actual_roi, z_score, recommended_qty,
                metrics, resolved_at
            )
            SELECT
                call_id,
                snapshot_id,
                snapshot_ts,
                item_id,
                CASE (call_id % 3) WHEN 0 THEN 'DIP' WHEN 1 THEN 'WALL_GAP' ELSE 'RAID_PRE' END,
                'Local DWH seed signal from Lake snapshot',
                'v4.2-local',
                CASE (call_id % 4) WHEN 0 THEN 'hit' WHEN 1 THEN 'partial' WHEN 2 THEN 'missed' ELSE 'pending' END,
                entry_price,
                GREATEST(target_price, entry_price + 100),
                ROUND(entry_price * 1.12)::bigint,
                ROUND(entry_price * 1.22)::bigint,
                GREATEST(50, ROUND(entry_price * 0.14)::bigint),
                14.0,
                CASE (call_id % 4) WHEN 0 THEN 16.5 WHEN 1 THEN 7.2 WHEN 2 THEN -4.5 ELSE 0.0 END,
                -1.85,
                20,
                jsonb_build_object(
                    'p_fill', 0.72,
                    'ev_roi', 11.4,
                    'bounces', 3,
                    'peak_hour_utc', 19,
                    'list_hours', 24,
                    'cheap_qty', cheap_qty,
                    'gap_qty', gap_qty,
                    'avg_sold_hr', GREATEST(1, est_sold_qty)
                ),
                CASE WHEN (call_id % 4) = 3 THEN NULL ELSE snapshot_ts + INTERVAL '12 hours' END
            FROM sample_ticks;
            """
        )
        inserted_calls = cur.rowcount

    # Индексы public.market_ticks (как в проде после Этапа 1)
    cur.execute("CREATE UNIQUE INDEX uq_market_ticks_snap_item ON public.market_ticks (snapshot_id, item_id);")
    cur.execute("CREATE INDEX ix_market_ticks_snapshot_ts ON public.market_ticks (snapshot_ts);")
    cur.execute("CREATE INDEX ix_market_ticks_item_ts ON public.market_ticks (item_id, snapshot_ts);")
    cur.execute("CREATE INDEX ix_market_ticks_item_snap ON public.market_ticks (item_id, snapshot_id);")
    cur.execute("CREATE INDEX ix_market_ticks_source_snap ON public.market_ticks (source, snapshot_id);")

    print(
        f"[2/6] public refs готовы за {time.perf_counter() - t0:.2f}s: "
        f"items_meta={len(all_item_ids):,}, signal_calls={inserted_calls:,}"
    )


def _build_bench_tables(cur, scale_factor: int) -> None:
    cur.execute(
        """
        SELECT
            MIN(snapshot_ts),
            MAX(snapshot_ts),
            MAX(id),
            MAX(snapshot_id),
            ((MAX(snapshot_ts) AT TIME ZONE 'UTC')::date - (MIN(snapshot_ts) AT TIME ZONE 'UTC')::date + 1)
        FROM public.market_ticks
        """
    )
    min_ts, max_ts, max_id, max_snap_id, span_days = cur.fetchone()
    span_days = max(1, int(span_days))
    id_stride = int(max_id) + 1_000_000
    snap_stride = int(max_snap_id) + 1_000

    # 1. bench.market_ticks_raw — плоская таблица БЕЗ индексов и БЕЗ партиций («БЫЛО»)
    t0 = time.perf_counter()
    cur.execute(
        """
        CREATE TABLE bench.market_ticks_raw (
            id BIGINT NOT NULL,
            snapshot_id INTEGER NOT NULL,
            snapshot_ts TIMESTAMPTZ NOT NULL,
            day_of_week SMALLINT NOT NULL,
            hour_of_day SMALLINT NOT NULL,
            source VARCHAR(32) NOT NULL,
            item_id INTEGER NOT NULL,
            min_buyout BIGINT NOT NULL,
            entry_price BIGINT NOT NULL,
            wall_price BIGINT,
            market_value BIGINT NOT NULL,
            quantity INTEGER NOT NULL,
            num_auctions INTEGER NOT NULL,
            cheap_qty INTEGER NOT NULL,
            gap_qty INTEGER NOT NULL,
            book_p25_price BIGINT NOT NULL,
            est_sold_qty INTEGER NOT NULL,
            est_sold_vwap BIGINT NOT NULL
        );
        """
    )
    cur.execute(
        """
        INSERT INTO bench.market_ticks_raw (
            id, snapshot_id, snapshot_ts, day_of_week, hour_of_day, source, item_id,
            min_buyout, entry_price, wall_price, market_value, quantity, num_auctions,
            cheap_qty, gap_qty, book_p25_price, est_sold_qty, est_sold_vwap
        )
        SELECT
            t.id + (g.copy_idx::bigint * %s) AS id,
            t.snapshot_id + ((%s - 1 - g.copy_idx) * %s) AS snapshot_id,
            (t.snapshot_ts - (g.copy_idx * %s) * INTERVAL '1 day') AS snapshot_ts,
            (EXTRACT(ISODOW FROM ((t.snapshot_ts - (g.copy_idx * %s) * INTERVAL '1 day') AT TIME ZONE 'UTC'))::smallint - 1) AS day_of_week,
            EXTRACT(HOUR FROM ((t.snapshot_ts - (g.copy_idx * %s) * INTERVAL '1 day') AT TIME ZONE 'UTC'))::smallint AS hour_of_day,
            t.source,
            t.item_id,
            CASE
                WHEN g.copy_idx = 0 THEN t.min_buyout
                ELSE GREATEST(1, ROUND(t.min_buyout * (1.0 + (((t.item_id * 31 + g.copy_idx * 17) %% 15) - 7) / 100.0))::bigint)
            END AS min_buyout,
            CASE
                WHEN g.copy_idx = 0 THEN t.entry_price
                ELSE GREATEST(1, ROUND(t.entry_price * (1.0 + (((t.item_id * 31 + g.copy_idx * 17) %% 15) - 7) / 100.0))::bigint)
            END AS entry_price,
            CASE
                WHEN t.wall_price IS NULL THEN NULL
                WHEN g.copy_idx = 0 THEN t.wall_price
                ELSE GREATEST(1, ROUND(t.wall_price * (1.0 + (((t.item_id * 31 + g.copy_idx * 17) %% 15) - 7) / 100.0))::bigint)
            END AS wall_price,
            t.market_value,
            t.quantity,
            t.num_auctions,
            t.cheap_qty,
            t.gap_qty,
            t.book_p25_price,
            t.est_sold_qty,
            CASE
                WHEN g.copy_idx = 0 OR t.est_sold_vwap <= 0 THEN t.est_sold_vwap
                ELSE GREATEST(1, ROUND(t.est_sold_vwap * (1.0 + (((t.item_id * 31 + g.copy_idx * 17) %% 15) - 7) / 100.0))::bigint)
            END AS est_sold_vwap
        FROM public.market_ticks AS t
        CROSS JOIN generate_series(0, %s - 1) AS g(copy_idx);
        """,
        (id_stride, scale_factor, snap_stride, span_days, span_days, span_days, scale_factor),
    )
    raw_rows = cur.rowcount
    print(f"[3/6] bench.market_ticks_raw (scale={scale_factor}x): {raw_rows:,} строк за {time.perf_counter() - t0:.2f}s")

    # 2. bench.market_ticks_opt — декларативное партиционирование по неделям UTC + составной B-tree («СТАЛО»)
    t1 = time.perf_counter()
    cur.execute(
        """
        CREATE TABLE bench.market_ticks_opt (
            id BIGINT NOT NULL,
            snapshot_id INTEGER NOT NULL,
            snapshot_ts TIMESTAMPTZ NOT NULL,
            day_of_week SMALLINT NOT NULL,
            hour_of_day SMALLINT NOT NULL,
            source VARCHAR(32) NOT NULL,
            item_id INTEGER NOT NULL,
            min_buyout BIGINT NOT NULL,
            entry_price BIGINT NOT NULL,
            wall_price BIGINT,
            market_value BIGINT NOT NULL,
            quantity INTEGER NOT NULL,
            num_auctions INTEGER NOT NULL,
            cheap_qty INTEGER NOT NULL,
            gap_qty INTEGER NOT NULL,
            book_p25_price BIGINT NOT NULL,
            est_sold_qty INTEGER NOT NULL,
            est_sold_vwap BIGINT NOT NULL
        ) PARTITION BY RANGE (snapshot_ts);
        """
    )

    oldest_ts = min_ts.astimezone(timezone.utc) - timedelta(days=(scale_factor - 1) * span_days)
    newest_ts = max_ts.astimezone(timezone.utc)
    week_cursor = (oldest_ts - timedelta(days=oldest_ts.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    end_limit = newest_ts + timedelta(days=7)

    part_count = 0
    while week_cursor < end_limit:
        next_week = week_cursor + timedelta(days=7)
        part_name = f"market_ticks_opt_p_{week_cursor.strftime('%Y_%m_%d')}"
        cur.execute(
            f"""
            CREATE TABLE bench.{part_name}
            PARTITION OF bench.market_ticks_opt
            FOR VALUES FROM (%s) TO (%s);
            """,
            (week_cursor, next_week),
        )
        week_cursor = next_week
        part_count += 1

    cur.execute(
        """
        CREATE TABLE bench.market_ticks_opt_default
        PARTITION OF bench.market_ticks_opt DEFAULT;
        """
    )

    cur.execute("INSERT INTO bench.market_ticks_opt SELECT * FROM bench.market_ticks_raw;")
    opt_rows = cur.rowcount

    # Индексы строим после массовой загрузки — компактнее и быстрее
    cur.execute("CREATE INDEX idx_bench_ticks_opt_item_ts ON bench.market_ticks_opt (item_id, snapshot_ts);")
    cur.execute("CREATE INDEX idx_bench_ticks_opt_ts ON bench.market_ticks_opt (snapshot_ts);")
    print(
        f"[4/6] bench.market_ticks_opt: {opt_rows:,} строк, {part_count} нед. партиций + 2 индекса за {time.perf_counter() - t1:.2f}s"
    )

    # 3. bench.mv_daily_item_stats — Materialized View с UNIQUE индексом для CONCURRENTLY
    t2 = time.perf_counter()
    cur.execute(
        """
        CREATE MATERIALIZED VIEW bench.mv_daily_item_stats AS
        SELECT
            (t.snapshot_ts AT TIME ZONE 'UTC')::date AS snapshot_date_utc,
            t.item_id,
            COALESCE(m.name, 'Item_' || t.item_id::text) AS item_name,
            COALESCE(m.category, 'unknown') AS category,
            COUNT(*)::integer AS ticks_count,
            ROUND(MIN(t.entry_price)::numeric / 10000.0, 4) AS min_entry_gold,
            ROUND((PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY t.entry_price))::numeric / 10000.0, 4) AS median_entry_gold,
            ROUND((PERCENTILE_CONT(0.90) WITHIN GROUP (ORDER BY t.entry_price))::numeric / 10000.0, 4) AS p90_entry_gold,
            ROUND(MAX(t.entry_price)::numeric / 10000.0, 4) AS max_entry_gold,
            ROUND(AVG(t.quantity)::numeric, 1) AS avg_quantity,
            ROUND(AVG(t.num_auctions)::numeric, 1) AS avg_num_auctions,
            COALESCE(SUM(t.est_sold_qty), 0)::bigint AS total_est_sold_qty,
            ROUND(COALESCE(SUM(t.est_sold_qty::numeric * t.est_sold_vwap::numeric), 0) / 10000.0, 2) AS total_est_turnover_gold
        FROM bench.market_ticks_opt AS t
        LEFT JOIN public.items_meta AS m
            ON t.item_id = m.item_id
        WHERE t.entry_price > 0
        GROUP BY 1, 2, 3, 4
        WITH DATA;
        """
    )
    cur.execute(
        "CREATE UNIQUE INDEX uq_bench_mv_daily_item_stats ON bench.mv_daily_item_stats (snapshot_date_utc, item_id);"
    )
    cur.execute(
        "CREATE INDEX idx_bench_mv_daily_date_cat ON bench.mv_daily_item_stats (snapshot_date_utc, category);"
    )
    cur.execute("SELECT COUNT(*) FROM bench.mv_daily_item_stats;")
    mv_rows = cur.fetchone()[0]
    print(f"[5/6] bench.mv_daily_item_stats: {mv_rows:,} строк + UNIQUE INDEX за {time.perf_counter() - t2:.2f}s")


def _print_summary(cur) -> None:
    cur.execute(
        """
        SELECT
            'public.market_ticks' AS obj,
            (SELECT COUNT(*) FROM public.market_ticks) AS cnt,
            pg_size_pretty(pg_total_relation_size('public.market_ticks')) AS sz
        UNION ALL
        SELECT
            'bench.market_ticks_raw',
            (SELECT COUNT(*) FROM bench.market_ticks_raw),
            pg_size_pretty(pg_total_relation_size('bench.market_ticks_raw'))
        UNION ALL
        SELECT
            'bench.market_ticks_opt (all parts)',
            (SELECT COUNT(*) FROM bench.market_ticks_opt),
            pg_size_pretty(
                (SELECT SUM(pg_total_relation_size(c.oid))
                 FROM pg_inherits i
                 JOIN pg_class c ON c.oid = i.inhrelid
                 WHERE i.inhparent = 'bench.market_ticks_opt'::regclass)
            )
        UNION ALL
        SELECT
            'bench.mv_daily_item_stats',
            (SELECT COUNT(*) FROM bench.mv_daily_item_stats),
            pg_size_pretty(pg_total_relation_size('bench.mv_daily_item_stats'));
        """
    )
    print("\n--- Сводка локального полигона ---")
    for obj, cnt, sz in cur.fetchall():
        print(f"  {obj:<36} | строк: {cnt:>10,} | размер: {sz}")

    cur.execute(
        """
        SELECT
            MIN(snapshot_ts AT TIME ZONE 'UTC')::date,
            MAX(snapshot_ts AT TIME ZONE 'UTC')::date
        FROM bench.market_ticks_opt
        """
    )
    d_min, d_max = cur.fetchone()
    print(f"  Диапазон дат в bench: [{d_min} .. {d_max}]")


def main() -> None:
    parser = argparse.ArgumentParser(description="Загрузка Parquet Lake в локальный Docker PostgreSQL для бенчмарков и dbt.")
    parser.add_argument("--scale-factor", type=int, default=7, help="Множитель объёма для схемы bench (по умолчанию 7 -> ~4 млн строк)")
    parser.add_argument("--lake-dir", type=Path, default=DEFAULT_LAKE_DIR, help="Путь к data/market_ticks в Lake")
    args = parser.parse_args()

    if args.scale_factor < 1:
        raise ValueError("--scale-factor должен быть >= 1")

    cfg = _load_local_env()
    print(f"Подключение к локальному Postgres {cfg['host']}:{cfg['port']}/{cfg['dbname']} (scale={args.scale_factor}x)...")

    conn = psycopg2.connect(**cfg)
    try:
        with conn.cursor() as cur:
            cur.execute("SET synchronous_commit = off;")
            cur.execute("CREATE SCHEMA IF NOT EXISTS bench;")
            cur.execute("DROP SCHEMA IF EXISTS bench CASCADE; CREATE SCHEMA bench;")
            cur.execute("DROP TABLE IF EXISTS public.market_ticks, public.signal_calls, public.snapshot_runs, public.items_meta CASCADE;")

            cur.execute(
                """
                CREATE TABLE public.snapshot_runs (
                    id INTEGER PRIMARY KEY,
                    source VARCHAR(32) NOT NULL,
                    snapshot_ts TIMESTAMPTZ NOT NULL,
                    gap_minutes DOUBLE PRECISION,
                    is_continuous BOOLEAN NOT NULL DEFAULT TRUE,
                    tracked_items_count INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE public.items_meta (
                    item_id INTEGER PRIMARY KEY,
                    name VARCHAR(255) NOT NULL,
                    icon_name VARCHAR(255),
                    category VARCHAR(32) NOT NULL DEFAULT 'shadow',
                    max_stack INTEGER NOT NULL DEFAULT 20,
                    vendor_sell_price INTEGER NOT NULL DEFAULT 0,
                    tsm_market_value INTEGER NOT NULL DEFAULT 0,
                    tsm_historical_value INTEGER NOT NULL DEFAULT 0,
                    tsm_sale_rate DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                    is_active_pool BOOLEAN NOT NULL DEFAULT TRUE,
                    is_hidden BOOLEAN NOT NULL DEFAULT FALSE,
                    velocity_score DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                    meta_resolved BOOLEAN NOT NULL DEFAULT FALSE,
                    meta_retry_after TIMESTAMPTZ,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );

                CREATE TABLE public.signal_calls (
                    id INTEGER PRIMARY KEY,
                    snapshot_id INTEGER NOT NULL,
                    called_at TIMESTAMPTZ NOT NULL,
                    item_id INTEGER NOT NULL,
                    tag VARCHAR(32) NOT NULL,
                    reason TEXT,
                    model_version VARCHAR(32) NOT NULL DEFAULT 'v4',
                    status VARCHAR(16) NOT NULL DEFAULT 'pending',
                    buy_price_copper BIGINT NOT NULL,
                    predicted_sell_copper BIGINT NOT NULL,
                    local_median_copper BIGINT NOT NULL,
                    max_observed_copper BIGINT NOT NULL,
                    predicted_profit_copper BIGINT NOT NULL,
                    predicted_roi DOUBLE PRECISION NOT NULL,
                    actual_roi DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                    z_score DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                    recommended_qty INTEGER NOT NULL DEFAULT 1,
                    metrics JSONB NOT NULL DEFAULT '{}'::jsonb,
                    resolved_at TIMESTAMPTZ
                );

                CREATE TABLE public.market_ticks (
                    id BIGINT PRIMARY KEY,
                    snapshot_id INTEGER NOT NULL,
                    snapshot_ts TIMESTAMPTZ NOT NULL,
                    day_of_week SMALLINT NOT NULL,
                    hour_of_day SMALLINT NOT NULL,
                    source VARCHAR(32) NOT NULL,
                    item_id INTEGER NOT NULL,
                    min_buyout BIGINT NOT NULL,
                    entry_price BIGINT NOT NULL,
                    wall_price BIGINT,
                    market_value BIGINT NOT NULL,
                    quantity INTEGER NOT NULL,
                    num_auctions INTEGER NOT NULL,
                    cheap_qty INTEGER NOT NULL,
                    gap_qty INTEGER NOT NULL,
                    book_p25_price BIGINT NOT NULL,
                    est_sold_qty INTEGER NOT NULL,
                    est_sold_vwap BIGINT NOT NULL
                );
                """
            )

            _copy_parquet_into_public(cur, args.lake_dir)
            _populate_public_refs(cur)
            _build_bench_tables(cur, args.scale_factor)
        conn.commit()

        # VACUUM ANALYZE и тест CONCURRENTLY Refresh вне транзакции
        conn.autocommit = True
        t_vac = time.perf_counter()
        with conn.cursor() as cur:
            cur.execute("VACUUM ANALYZE public.market_ticks;")
            cur.execute("VACUUM ANALYZE public.items_meta;")
            cur.execute("VACUUM ANALYZE public.snapshot_runs;")
            cur.execute("VACUUM ANALYZE bench.market_ticks_raw;")
            cur.execute("VACUUM ANALYZE bench.market_ticks_opt;")
            cur.execute("VACUUM ANALYZE bench.mv_daily_item_stats;")
            cur.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY bench.mv_daily_item_stats;")
            print(f"[6/6] VACUUM ANALYZE + REFRESH CONCURRENTLY OK за {time.perf_counter() - t_vac:.2f}s")
            _print_summary(cur)
    finally:
        conn.close()


if __name__ == "__main__":
    main()