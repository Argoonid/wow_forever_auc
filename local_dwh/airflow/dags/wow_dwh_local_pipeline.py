import csv
import io
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg2
import pyarrow.parquet as pq
from airflow import DAG
from airflow.operators.bash import BashOperator
from airflow.operators.python import PythonOperator

logger = logging.getLogger("wow_dwh_local_pipeline")

LAKE_DIR = Path("/opt/wow_lake")
DBT_BIN = "/home/airflow/dbt-venv/bin/dbt"
DBT_PROJECT_DIR = "/opt/wow_dbt"
DBT_COMMON_FLAGS = (
    f"--project-dir {DBT_PROJECT_DIR} "
    f"--profiles-dir {DBT_PROJECT_DIR} "
    "--target local "
    "--target-path /tmp/dbt_target "
    "--log-path /tmp/dbt_logs"
)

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


def _pg_connect():
    return psycopg2.connect(
        host=os.environ.get("DBT_LOCAL_PG_HOST", "postgres"),
        port=int(os.environ.get("DBT_LOCAL_PG_PORT", "5432")),
        user=os.environ.get("DBT_LOCAL_PG_USER", "wow_dwh"),
        password=os.environ.get("DBT_LOCAL_PG_PASSWORD", "wow_dwh_local"),
        dbname=os.environ.get("DBT_LOCAL_PG_DBNAME", "wow_forever_dwh"),
    )


def _fmt_ts(val: object) -> str:
    if isinstance(val, datetime):
        dt = val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    return str(val)


def load_latest_parquet_batch() -> None:
    """Идемпотентно загружает свежую дневную партицию Parquet в локальный Postgres."""
    files = sorted(LAKE_DIR.glob("dt=*/market_ticks.parquet"))
    if not files:
        raise FileNotFoundError(f"В {LAKE_DIR} не найдено ни одного Parquet-файла.")

    latest_file = files[-1]
    partition_dt = latest_file.parent.name.removeprefix("dt=")
    t0 = time.perf_counter()

    tbl = pq.read_table(latest_file, columns=PARQUET_COLS)
    cols = tbl.to_pydict()
    total_rows = tbl.num_rows
    if total_rows == 0:
        logger.info("Партиция dt=%s пуста — пропуск.", partition_dt)
        return

    buf = io.StringIO()
    writer = csv.writer(buf)
    for i in range(total_rows):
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

    conn = _pg_connect()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    "CREATE TEMP TABLE tmp_batch_ticks (LIKE public.market_ticks) ON COMMIT DROP;"
                )
                cur.copy_expert(
                    f"COPY tmp_batch_ticks ({', '.join(PARQUET_COLS)}) FROM STDIN WITH (FORMAT csv, NULL '')",
                    buf,
                )

                cur.execute(
                    """
                    INSERT INTO public.snapshot_runs (id, source, snapshot_ts, gap_minutes, is_continuous, tracked_items_count)
                    SELECT
                        snapshot_id,
                        MIN(source),
                        MIN(snapshot_ts),
                        60.0,
                        TRUE,
                        COUNT(*)::integer
                    FROM tmp_batch_ticks
                    GROUP BY snapshot_id
                    ON CONFLICT (id) DO NOTHING;
                    """
                )
                inserted_runs = cur.rowcount

                cur.execute(
                    """
                    INSERT INTO public.items_meta (item_id, name, icon_name, category)
                    SELECT DISTINCT
                        item_id,
                        'Item_' || item_id::text,
                        'inv_misc_questionmark',
                        'reagents'
                    FROM tmp_batch_ticks
                    ON CONFLICT (item_id) DO NOTHING;
                    """
                )
                inserted_items = cur.rowcount

                cur.execute(
                    f"""
                    INSERT INTO public.market_ticks ({', '.join(PARQUET_COLS)})
                    SELECT {', '.join(PARQUET_COLS)}
                    FROM tmp_batch_ticks
                    ON CONFLICT DO NOTHING;
                    """
                )
                inserted_ticks = cur.rowcount

        logger.info(
            "Batch dt=%s обработан за %.2fs: прочитано=%d | добавлено ticks=%d, runs=%d, items=%d (идемпотентно).",
            partition_dt,
            time.perf_counter() - t0,
            total_rows,
            inserted_ticks,
            inserted_runs,
            inserted_items,
        )
    finally:
        conn.close()


def refresh_bench_mv() -> None:
    """Обновляет Materialized View без блокировки читателей."""
    t0 = time.perf_counter()
    conn = _pg_connect()
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY bench.mv_daily_item_stats;")
            cur.execute("SELECT COUNT(*) FROM bench.mv_daily_item_stats;")
            mv_rows = cur.fetchone()[0]
        logger.info(
            "REFRESH MATERIALIZED VIEW CONCURRENTLY bench.mv_daily_item_stats OK за %.2fs (строк: %d).",
            time.perf_counter() - t0,
            mv_rows,
        )
    finally:
        conn.close()


default_args = {
    "owner": "wow_dwh",
    "depends_on_past": False,
    "retries": 2,
    "retry_delay": timedelta(minutes=2),
}

with DAG(
    dag_id="wow_dwh_local_pipeline",
    description="Локальный DWH-пайплайн WoW Forever: Parquet ingest -> dbt snapshot (SCD2) -> dbt build + tests -> MV refresh",
    default_args=default_args,
    start_date=datetime(2026, 12, 1, tzinfo=timezone.utc),
    schedule="@hourly",
    catchup=False,
    max_active_runs=1,
    tags=["wow_dwh", "local", "dbt", "postgres"],
) as dag:
    task_1_load_batch = PythonOperator(
        task_id="task_1_load_batch",
        python_callable=load_latest_parquet_batch,
    )

    task_2_dbt_snapshot = BashOperator(
        task_id="task_2_dbt_snapshot",
        bash_command=f"{DBT_BIN} snapshot {DBT_COMMON_FLAGS}",
    )

    task_3_dbt_build = BashOperator(
        task_id="task_3_dbt_build",
        bash_command=f"{DBT_BIN} build {DBT_COMMON_FLAGS}",
    )

    task_4_refresh_mv = PythonOperator(
        task_id="task_4_refresh_mv",
        python_callable=refresh_bench_mv,
    )

    task_1_load_batch >> task_2_dbt_snapshot >> task_3_dbt_build >> task_4_refresh_mv