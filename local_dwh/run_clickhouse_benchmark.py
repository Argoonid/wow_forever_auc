import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
import psycopg2
from dotenv import load_dotenv

LOCAL_DWH_DIR = Path(__file__).resolve().parent
RESULTS_MD_PATH = LOCAL_DWH_DIR / "benchmark_results.md"
OLAP_ROW_PREFIX = "| Полная OLAP-агрегация (4 млн строк, P50/P90 по категориям и дням)"
STEP5_HEADING = "## Шаг 5. OLTP (PostgreSQL 16) vs OLAP (ClickHouse)"


def _load_env() -> dict[str, str]:
    env_file = LOCAL_DWH_DIR / ".env"
    if env_file.is_file():
        load_dotenv(env_file, override=False)
    return {
        "pg_host": os.getenv("LOCAL_PG_HOST", "127.0.0.1"),
        "pg_port": os.getenv("LOCAL_PG_PORT", "5434"),
        "pg_user": os.getenv("POSTGRES_USER", "wow_dwh"),
        "pg_password": os.getenv("POSTGRES_PASSWORD", "wow_dwh_local"),
        "pg_dbname": os.getenv("POSTGRES_DB", "wow_forever_dwh"),
        "ch_host": os.getenv("CLICKHOUSE_HOST", "127.0.0.1"),
        "ch_http_port": os.getenv("CLICKHOUSE_HTTP_PORT", "8123"),
        "ch_user": os.getenv("CLICKHOUSE_USER", "wow_ch"),
        "ch_password": os.getenv("CLICKHOUSE_PASSWORD", "wow_ch_local"),
        "ch_db": os.getenv("CLICKHOUSE_DB", "wow_olap"),
    }


def _sql_escape(val: str) -> str:
    return val.replace("\\", "\\\\").replace("'", "\\'")


def _ch_exec(client: httpx.Client, sql: str) -> str:
    resp = client.post("/", content=sql.encode("utf-8"))
    if resp.status_code != 200:
        raise RuntimeError(f"ClickHouse HTTP {resp.status_code}: {resp.text.strip()}")
    return resp.text.strip()


def _ch_query_json(client: httpx.Client, sql: str) -> dict:
    resp = client.post("/", content=f"{sql.rstrip().rstrip(';')}\nFORMAT JSON".encode("utf-8"))
    if resp.status_code != 200:
        raise RuntimeError(f"ClickHouse HTTP {resp.status_code}: {resp.text.strip()}")
    return resp.json()


def _parse_pg_buffers(plan_lines: list[str]) -> tuple[int, int, int, int]:
    for line in plan_lines:
        stripped = line.strip()
        if stripped.startswith("Planning:") or stripped.startswith("Planning Time:"):
            break
        if stripped.startswith("Buffers:"):
            payload = stripped.removeprefix("Buffers:").strip()
            s_hit = s_read = t_read = t_written = 0
            m_shared = re.search(r"shared\s+([^,]+)", payload)
            if m_shared:
                seg = m_shared.group(1)
                mh = re.search(r"hit=(\d+)", seg)
                mr = re.search(r"read=(\d+)", seg)
                if mh:
                    s_hit = int(mh.group(1))
                if mr:
                    s_read = int(mr.group(1))
            m_temp = re.search(r"temp\s+([^,]+)", payload)
            if m_temp:
                seg = m_temp.group(1)
                mr = re.search(r"read=(\d+)", seg)
                mw = re.search(r"written=(\d+)", seg)
                if mr:
                    t_read = int(mr.group(1))
                if mw:
                    t_written = int(mw.group(1))
            return s_hit, s_read, t_read, t_written
    return 0, 0, 0, 0


def _fmt_bytes(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 ** 3):.2f} GB"
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 ** 2):.1f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


def _load_clickhouse_from_pg(ch: httpx.Client, cfg: dict[str, str]) -> dict:
    ch_db = cfg["ch_db"]
    pg_db = _sql_escape(cfg["pg_dbname"])
    pg_user = _sql_escape(cfg["pg_user"])
    pg_pass = _sql_escape(cfg["pg_password"])

    t0 = time.perf_counter()
    _ch_exec(ch, f"CREATE DATABASE IF NOT EXISTS {ch_db}")
    _ch_exec(ch, f"DROP TABLE IF EXISTS {ch_db}.items_meta")
    _ch_exec(ch, f"DROP TABLE IF EXISTS {ch_db}.market_ticks")

    _ch_exec(
        ch,
        f"""
        CREATE TABLE {ch_db}.items_meta (
            item_id Int32,
            category LowCardinality(String)
        ) ENGINE = MergeTree()
        ORDER BY item_id
        """,
    )
    _ch_exec(
        ch,
        f"""
        INSERT INTO {ch_db}.items_meta
        SELECT
            toInt32(item_id),
            toString(category)
        FROM postgresql('postgres:5432', '{pg_db}', 'items_meta', '{pg_user}', '{pg_pass}', 'public')
        """,
    )

    _ch_exec(
        ch,
        f"""
        CREATE TABLE {ch_db}.market_ticks (
            snapshot_ts DateTime('UTC'),
            snapshot_date Date,
            snapshot_id Int32,
            item_id Int32,
            category LowCardinality(String),
            entry_price Int64,
            quantity Int32,
            num_auctions Int32,
            est_sold_qty Int32,
            est_sold_vwap Int64
        ) ENGINE = MergeTree()
        PARTITION BY toYYYYMM(snapshot_ts)
        ORDER BY (category, snapshot_date, item_id, snapshot_ts)
        """,
    )
    _ch_exec(
        ch,
        f"""
        INSERT INTO {ch_db}.market_ticks
        SELECT
            toDateTime(t.snapshot_ts, 'UTC') AS snapshot_ts,
            toDate(t.snapshot_ts, 'UTC') AS snapshot_date,
            toInt32(t.snapshot_id) AS snapshot_id,
            toInt32(t.item_id) AS item_id,
            coalesce(nullIf(m.category, ''), 'unknown') AS category,
            toInt64(t.entry_price) AS entry_price,
            toInt32(t.quantity) AS quantity,
            toInt32(t.num_auctions) AS num_auctions,
            toInt32(t.est_sold_qty) AS est_sold_qty,
            toInt64(t.est_sold_vwap) AS est_sold_vwap
        FROM postgresql('postgres:5432', '{pg_db}', 'market_ticks_raw', '{pg_user}', '{pg_pass}', 'bench') AS t
        LEFT JOIN {ch_db}.items_meta AS m
            ON toInt32(t.item_id) = m.item_id
        """,
    )
    load_sec = time.perf_counter() - t0

    parts = _ch_query_json(
        ch,
        f"""
        SELECT
            sum(rows) AS rows,
            sum(bytes_on_disk) AS bytes_on_disk,
            sum(data_uncompressed_bytes) AS uncompressed_bytes,
            count() AS parts_cnt
        FROM system.parts
        WHERE database = '{ch_db}' AND table = 'market_ticks' AND active = 1
        """,
    )["data"][0]

    return {
        "load_sec": load_sec,
        "rows": int(parts["rows"]),
        "bytes_on_disk": int(parts["bytes_on_disk"]),
        "uncompressed_bytes": int(parts["uncompressed_bytes"]),
        "parts_cnt": int(parts["parts_cnt"]),
    }


def _update_benchmark_markdown(summary_row: str, section_md: str) -> None:
    if not RESULTS_MD_PATH.is_file():
        RESULTS_MD_PATH.write_text(f"# Local DWH Benchmarks\n\n{section_md}\n", encoding="utf-8")
        return

    text = RESULTS_MD_PATH.read_text(encoding="utf-8")

    # 1. Идемпотентно обновляем или добавляем 1 строку сравнения в сводную таблицу
    lines = text.splitlines()
    replaced_row = False
    for idx, line in enumerate(lines):
        if line.startswith(OLAP_ROW_PREFIX):
            lines[idx] = summary_row
            replaced_row = True
            break

    if not replaced_row:
        insert_at = None
        in_summary = False
        for idx, line in enumerate(lines):
            if line.strip() == "## Сводная таблица результатов":
                in_summary = True
                continue
            if in_summary and line.startswith("|"):
                insert_at = idx + 1
            elif in_summary and insert_at is not None and not line.startswith("|"):
                break
        if insert_at is not None:
            lines.insert(insert_at, summary_row)

    text = "\n".join(lines)

    # 2. Идемпотентно заменяем или дописываем подробный раздел Шага 5
    marker = f"\n{STEP5_HEADING}"
    if marker in text:
        text = text.split(marker, 1)[0].rstrip() + "\n\n" + section_md + "\n"
    else:
        text = text.rstrip() + "\n\n" + section_md + "\n"

    RESULTS_MD_PATH.write_text(text, encoding="utf-8")


def main() -> None:
    cfg = _load_env()
    ch_url = f"http://{cfg['ch_host']}:{cfg['ch_http_port']}"

    ch_client = httpx.Client(
        base_url=ch_url,
        auth=(cfg["ch_user"], cfg["ch_password"]),
        timeout=180.0,
    )
    pg_conn = psycopg2.connect(
        host=cfg["pg_host"],
        port=cfg["pg_port"],
        user=cfg["pg_user"],
        password=cfg["pg_password"],
        dbname=cfg["pg_dbname"],
    )

    try:
        ch_version = _ch_exec(ch_client, "SELECT version()")
        with pg_conn.cursor() as cur:
            cur.execute("SELECT COUNT(*), pg_total_relation_size('bench.market_ticks_raw') FROM bench.market_ticks_raw;")
            pg_total_rows, pg_raw_bytes = cur.fetchone()
            cur.execute(
                """
                SELECT SUM(pg_total_relation_size(c.oid))
                FROM pg_inherits i
                JOIN pg_class c ON c.oid = i.inhrelid
                WHERE i.inhparent = 'bench.market_ticks_opt'::regclass;
                """
            )
            pg_opt_bytes = int(cur.fetchone()[0])

        print(f"[1/4] ClickHouse {ch_version} | загрузка {pg_total_rows:,} строк из PostgreSQL через postgresql()...")
        ch_load = _load_clickhouse_from_pg(ch_client, cfg)
        if ch_load["rows"] != pg_total_rows:
            raise RuntimeError(f"Расхождение числа строк: PG={pg_total_rows:,}, CH={ch_load['rows']:,}")

        comp_ratio = ch_load["uncompressed_bytes"] / max(ch_load["bytes_on_disk"], 1)
        pg_vs_ch_size = pg_opt_bytes / max(ch_load["bytes_on_disk"], 1)
        print(
            f"[2/4] Загружено {ch_load['rows']:,} строк за {ch_load['load_sec']:.2f}s | "
            f"вес в ClickHouse: {_fmt_bytes(ch_load['bytes_on_disk'])} "
            f"(сжатие {comp_ratio:.1f}x, компактнее PG opt в {pg_vs_ch_size:.1f}x)"
        )

        # Полная OLAP-агрегация по ВСЕМ 4 млн строк (GROUP BY category, snapshot_date + P50/P90)
        pg_sql = """
SELECT
    COALESCE(NULLIF(m.category, ''), 'unknown') AS category,
    (t.snapshot_ts AT TIME ZONE 'UTC')::date AS snapshot_date_utc,
    COUNT(*)::bigint AS ticks_count,
    ROUND((PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY t.entry_price))::numeric / 10000.0, 4) AS p50_entry_gold,
    ROUND((PERCENTILE_CONT(0.90) WITHIN GROUP (ORDER BY t.entry_price))::numeric / 10000.0, 4) AS p90_entry_gold,
    COALESCE(SUM(t.est_sold_qty), 0)::bigint AS total_est_sold_qty,
    ROUND(COALESCE(SUM(t.est_sold_qty::numeric * t.est_sold_vwap::numeric), 0) / 10000.0, 2) AS total_est_turnover_gold
FROM bench.market_ticks_opt AS t
LEFT JOIN public.items_meta AS m
    ON t.item_id = m.item_id
WHERE t.entry_price > 0
GROUP BY 1, 2
ORDER BY 2 DESC, 7 DESC
        """.strip()

        ch_exact_sql = f"""
SELECT
    category,
    snapshot_date AS snapshot_date_utc,
    count() AS ticks_count,
    round(quantileExact(0.50)(entry_price) / 10000.0, 4) AS p50_entry_gold,
    round(quantileExact(0.90)(entry_price) / 10000.0, 4) AS p90_entry_gold,
    sum(toInt64(est_sold_qty)) AS total_est_sold_qty,
    round(sum(toFloat64(est_sold_qty) * toFloat64(est_sold_vwap)) / 10000.0, 2) AS total_est_turnover_gold
FROM {cfg['ch_db']}.market_ticks
WHERE entry_price > 0
GROUP BY category, snapshot_date
ORDER BY snapshot_date DESC, total_est_turnover_gold DESC
        """.strip()

        ch_approx_sql = ch_exact_sql.replace("quantileExact(", "quantile(")

        print("[3/4] Замер тяжёлой OLAP-агрегации по всем 4 млн строк (PG vs ClickHouse)...")

        with pg_conn.cursor() as cur:
            cur.execute(f"EXPLAIN (ANALYZE, BUFFERS) {pg_sql};")
            pg_plan_lines = [r[0] for r in cur.fetchall()]
        pg_conn.rollback()

        pg_plan_text = "\n".join(pg_plan_lines)
        pg_exec_ms = float(re.search(r"Execution Time:\s+([\d.]+)\s+ms", pg_plan_text).group(1))
        pg_rows = int(re.search(r"actual time=[\d.]+\.\.[\d.]+\s+rows=(\d+)", pg_plan_text).group(1))
        pg_hit, pg_read, pg_tr, pg_tw = _parse_pg_buffers(pg_plan_lines)
        pg_buf_str = f"hit={pg_hit:,} / read={pg_read:,}"
        if pg_tr or pg_tw:
            pg_buf_str += f" (temp r={pg_tr:,} / w={pg_tw:,})"

        ch_exact_res = _ch_query_json(ch_client, ch_exact_sql)
        ch_exact_ms = float(ch_exact_res["statistics"]["elapsed"]) * 1000.0
        ch_exact_rows = int(ch_exact_res["rows"])
        ch_exact_bytes = int(ch_exact_res["statistics"]["bytes_read"])

        ch_approx_res = _ch_query_json(ch_client, ch_approx_sql)
        ch_approx_ms = float(ch_approx_res["statistics"]["elapsed"]) * 1000.0
        ch_approx_rows = int(ch_approx_res["rows"])
        ch_approx_bytes = int(ch_approx_res["statistics"]["bytes_read"])

        if not (pg_rows == ch_exact_rows == ch_approx_rows):
            raise RuntimeError(
                f"Несовпадение групп: PG={pg_rows}, CH exact={ch_exact_rows}, CH approx={ch_approx_rows}"
            )

        speedup_exact = pg_exec_ms / max(ch_exact_ms, 0.001)
        speedup_approx = pg_exec_ms / max(ch_approx_ms, 0.001)

        summary_row = (
            f"{OLAP_ROW_PREFIX} | "
            f"`PG 16 Append + Sort + Aggregate` → `ClickHouse MergeTree (quantileExact / quantile)` | "
            f"{pg_exec_ms:.2f} | {ch_exact_ms:.2f} / {ch_approx_ms:.2f} | "
            f"**{speedup_exact:.1f}x / {speedup_approx:.1f}x** | "
            f"`{pg_buf_str}` | "
            f"`read {_fmt_bytes(ch_exact_bytes)} (disk {_fmt_bytes(ch_load['bytes_on_disk'])})` | "
            f"{pg_rows:,} |"
        )

        section_md = "\n".join(
            [
                STEP5_HEADING,
                "",
                f"- **Снято (UTC):** `{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}`",
                f"- **ClickHouse:** `v{ch_version}` (`MergeTree`, `PARTITION BY toYYYYMM(snapshot_ts)`, `ORDER BY (category, snapshot_date, item_id, snapshot_ts)`)",
                f"- **Объём данных:** `{ch_load['rows']:,}` идентичных строк (загружены напрямую из PostgreSQL за `{ch_load['load_sec']:.2f}s`)",
                f"- **Вес на диске:** PostgreSQL `raw` `{_fmt_bytes(pg_raw_bytes)}` / `opt` `{_fmt_bytes(pg_opt_bytes)}` vs ClickHouse `MergeTree` **`{_fmt_bytes(ch_load['bytes_on_disk'])}`** (компактнее `opt` в **{pg_vs_ch_size:.1f}x**, сжатие колонок `{comp_ratio:.1f}x`)",
                "",
                "| Движок / режим | Время (ms) | Ускорение vs PG | Объём чтения | Групп `(category, date)` |",
                "| :--- | ---: | :---: | :--- | ---: |",
                f"| PostgreSQL 16 (`bench.market_ticks_opt`, `PERCENTILE_CONT`) | {pg_exec_ms:.2f} | 1.0x | `{pg_buf_str}` | {pg_rows:,} |",
                f"| ClickHouse (`quantileExact` — точные квантили) | {ch_exact_ms:.2f} | **{speedup_exact:.1f}x** | `{_fmt_bytes(ch_exact_bytes)}` (только 5 колонок) | {ch_exact_rows:,} |",
                f"| ClickHouse (`quantile` — потоковые квантили) | {ch_approx_ms:.2f} | **{speedup_approx:.1f}x** | `{_fmt_bytes(ch_approx_bytes)}` (только 5 колонок) | {ch_approx_rows:,} |",
                "",
                "#### Запрос ClickHouse (`MergeTree`, без джойна на лету)",
                "",
                "```sql",
                ch_exact_sql + ";",
                "```",
                "",
                f"#### План PostgreSQL 16 — `{pg_exec_ms:.2f} ms` (`{pg_buf_str}`)",
                "",
                "```text",
                pg_plan_text,
                "```",
            ]
        )

        _update_benchmark_markdown(summary_row, section_md)

        print(f"[4/4] Результат дописан в {RESULTS_MD_PATH.relative_to(LOCAL_DWH_DIR.parent)}\n")
        print("--- Сводка OLTP vs OLAP (все 4,041,352 строк, P50 + P90 по категориям и дням) ---")
        print(f"  PostgreSQL 16 (PERCENTILE_CONT) : {pg_exec_ms:>8.2f} ms | {pg_buf_str} | disk opt={_fmt_bytes(pg_opt_bytes)}")
        print(f"  ClickHouse (quantileExact)      : {ch_exact_ms:>8.2f} ms | read={_fmt_bytes(ch_exact_bytes)} | disk={_fmt_bytes(ch_load['bytes_on_disk'])}  [{speedup_exact:.1f}x]")
        print(f"  ClickHouse (quantile approx)    : {ch_approx_ms:>8.2f} ms | read={_fmt_bytes(ch_approx_bytes)} | disk={_fmt_bytes(ch_load['bytes_on_disk'])}  [{speedup_approx:.1f}x]")
    finally:
        ch_client.close()
        pg_conn.close()


if __name__ == "__main__":
    main()