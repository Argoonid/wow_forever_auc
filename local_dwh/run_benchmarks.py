import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg2
from dotenv import load_dotenv

LOCAL_DWH_DIR = Path(__file__).resolve().parent
RESULTS_MD_PATH = LOCAL_DWH_DIR / "benchmark_results.md"


@dataclass
class PlanStats:
    label: str
    sql: str
    plan_text: str
    planning_ms: float
    execution_ms: float
    actual_rows: int
    shared_hit: int
    shared_read: int
    temp_read: int
    temp_written: int
    node_summary: str

    @property
    def total_shared(self) -> int:
        return self.shared_hit + self.shared_read

    @property
    def buffers_str(self) -> str:
        base = f"hit={self.shared_hit:,} / read={self.shared_read:,}"
        if self.temp_read or self.temp_written:
            base += f" (temp r={self.temp_read:,} / w={self.temp_written:,})"
        return base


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


def _parse_buffers(plan_lines: list[str]) -> tuple[int, int, int, int]:
    """Извлекает суммарные execution buffers из корневого узла плана (до блока Planning:)."""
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


def _summarize_nodes(plan_text: str, total_partitions: int) -> str:
    tags: list[str] = []

    touched_parts = len(set(re.findall(r"market_ticks_opt_(?:p_\d{4}_\d{2}_\d{2}|default)", plan_text)))
    if touched_parts > 0:
        if touched_parts < total_partitions:
            tags.append(f"Partition Pruning ({touched_parts}/{total_partitions} parts)")
        else:
            tags.append(f"All Partitions ({touched_parts}/{total_partitions} parts)")

    if "Parallel Seq Scan" in plan_text:
        tags.append("Parallel Seq Scan")
    elif "Seq Scan" in plan_text:
        tags.append("Seq Scan")

    if "Index Only Scan" in plan_text:
        tags.append("Index Only Scan")
    elif "Index Scan" in plan_text:
        tags.append("Index Scan")
    elif "Bitmap Heap Scan" in plan_text:
        tags.append("Bitmap Heap Scan")

    sort_methods = re.findall(r"Sort Method:\s+([^\n]+)", plan_text)
    if sort_methods:
        # Берём самую показательную (дисковую, если была, иначе первую)
        disk_sort = next((m.strip() for m in sort_methods if "external" in m.lower()), sort_methods[0].strip())
        tags.append(f"Sort: {disk_sort}")

    return " + ".join(tags) if tags else "Plan"


def _run_explain(
    conn,
    label: str,
    sql: str,
    total_partitions: int,
    local_settings: dict[str, str] | None = None,
) -> PlanStats:
    with conn.cursor() as cur:
        if local_settings:
            for k, v in local_settings.items():
                cur.execute(f"SET LOCAL {k} = %s;", (v,))
        cur.execute(f"EXPLAIN (ANALYZE, BUFFERS) {sql}")
        plan_lines = [r[0] for r in cur.fetchall()]
    conn.rollback()

    plan_text = "\n".join(plan_lines)
    m_plan = re.search(r"Planning Time:\s+([\d.]+)\s+ms", plan_text)
    m_exec = re.search(r"Execution Time:\s+([\d.]+)\s+ms", plan_text)
    m_rows = re.search(r"actual time=[\d.]+\.\.[\d.]+\s+rows=(\d+)", plan_text)

    s_hit, s_read, t_read, t_written = _parse_buffers(plan_lines)

    return PlanStats(
        label=label,
        sql=sql.strip(),
        plan_text=plan_text,
        planning_ms=float(m_plan.group(1)) if m_plan else 0.0,
        execution_ms=float(m_exec.group(1)) if m_exec else 0.0,
        actual_rows=int(m_rows.group(1)) if m_rows else 0,
        shared_hit=s_hit,
        shared_read=s_read,
        temp_read=t_read,
        temp_written=t_written,
        node_summary=_summarize_nodes(plan_text, total_partitions),
    )


def _format_speedup(before_ms: float, after_ms: float) -> str:
    if after_ms <= 0:
        return "n/a"
    ratio = before_ms / after_ms
    if ratio >= 10:
        return f"**{ratio:.1f}x**"
    return f"**{ratio:.2f}x**"


def main() -> None:
    cfg = _load_local_env()
    conn = psycopg2.connect(**cfg)

    try:
        # 1. Обновляем статистику планировщика на всех тестовых объектах
        conn.autocommit = True
        t_vac = time.perf_counter()
        with conn.cursor() as cur:
            for tbl in (
                "bench.market_ticks_raw",
                "bench.market_ticks_opt",
                "bench.mv_daily_item_stats",
                "public.items_meta",
            ):
                cur.execute(f"VACUUM ANALYZE {tbl};")
            print(f"[1/3] VACUUM ANALYZE завершён за {time.perf_counter() - t_vac:.2f}s")

            # Снимаем метаданные окружения и опорные параметры выборки
            cur.execute("SELECT version();")
            pg_version = cur.fetchone()[0].split(",")[0]

            cur.execute(
                """
                SELECT name, setting, COALESCE(unit, '')
                FROM pg_settings
                WHERE name IN ('shared_buffers', 'work_mem', 'effective_cache_size', 'random_page_cost')
                ORDER BY name;
                """
            )
            pg_params = {r[0]: f"{r[1]} {r[2]}".strip() for r in cur.fetchall()}

            cur.execute(
                """
                SELECT COUNT(*)
                FROM pg_inherits
                WHERE inhparent = 'bench.market_ticks_opt'::regclass;
                """
            )
            total_parts = int(cur.fetchone()[0])

            cur.execute("SELECT COUNT(*), MAX(snapshot_ts AT TIME ZONE 'UTC')::date FROM bench.market_ticks_opt;")
            total_rows, max_date = cur.fetchone()

            # Выбираем популярный предмет с плотной историей и высоким оборотом
            cur.execute(
                """
                SELECT m.item_id, m.name, COUNT(*) AS cnt
                FROM bench.market_ticks_opt AS t
                JOIN public.items_meta AS m ON m.item_id = t.item_id
                WHERE t.snapshot_ts >= (%s::date - 14)::timestamp AT TIME ZONE 'UTC'
                GROUP BY m.item_id, m.name
                ORDER BY SUM(t.est_sold_qty::numeric * t.est_sold_vwap::numeric) DESC, cnt DESC
                LIMIT 1;
                """,
                (max_date,),
            )
            pop_item_id, pop_item_name, _ = cur.fetchone()

        # Фиксируем воспроизводимые временные окна (строго полные сутки UTC)
        end_date = max_date  # 2026-12-11
        start_7d = end_date - timedelta(days=7)
        start_14d = end_date - timedelta(days=14)
        single_day = end_date - timedelta(days=3)
        single_day_next = single_day + timedelta(days=1)

        conn.autocommit = False

        cases_spec = [
            (
                "Кейс 1. Partition Pruning + составной индекс (7 дней по одному item_id)",
                f"Выборка тиков `{pop_item_name}` (`item_id={pop_item_id}`) за окно `[{start_7d} .. {end_date})`.",
                (
                    "БЫЛО (bench.market_ticks_raw)",
                    f"""
SELECT snapshot_ts, entry_price, wall_price, quantity, num_auctions, est_sold_qty
FROM bench.market_ticks_raw
WHERE item_id = {pop_item_id}
  AND snapshot_ts >= '{start_7d} 00:00:00+00'::timestamptz
  AND snapshot_ts < '{end_date} 00:00:00+00'::timestamptz
ORDER BY snapshot_ts;
                    """,
                    None,
                ),
                (
                    "СТАЛО (bench.market_ticks_opt)",
                    f"""
SELECT snapshot_ts, entry_price, wall_price, quantity, num_auctions, est_sold_qty
FROM bench.market_ticks_opt
WHERE item_id = {pop_item_id}
  AND snapshot_ts >= '{start_7d} 00:00:00+00'::timestamptz
  AND snapshot_ts < '{end_date} 00:00:00+00'::timestamptz
ORDER BY snapshot_ts;
                    """,
                    None,
                ),
            ),
            (
                "Кейс 2. Антипаттерн ::date vs SARGable полуинтервал (1 сутки на opt)",
                f"Агрегация одного дня `{single_day}` на партиционированной таблице `bench.market_ticks_opt`.",
                (
                    "БЫЛО (WHERE snapshot_ts::date = ...)",
                    f"""
SELECT COUNT(*) AS ticks, AVG(entry_price)::bigint AS avg_entry, SUM(est_sold_qty) AS sold_qty
FROM bench.market_ticks_opt
WHERE snapshot_ts::date = '{single_day}';
                    """,
                    None,
                ),
                (
                    "СТАЛО (WHERE snapshot_ts >= ... AND < ...)",
                    f"""
SELECT COUNT(*) AS ticks, AVG(entry_price)::bigint AS avg_entry, SUM(est_sold_qty) AS sold_qty
FROM bench.market_ticks_opt
WHERE snapshot_ts >= '{single_day} 00:00:00+00'::timestamptz
  AND snapshot_ts < '{single_day_next} 00:00:00+00'::timestamptz;
                    """,
                    None,
                ),
            ),
            (
                "Кейс 3. Тяжёлая 14-дневная агрегация (медианы + оборот) vs Materialized View",
                f"Расчёт дневных медиан (`PERCENTILE_CONT`) и оборота за 14 дней `[{start_14d} .. {end_date})`.",
                (
                    "БЫЛО (сырая bench.market_ticks_raw)",
                    f"""
SELECT
    (t.snapshot_ts AT TIME ZONE 'UTC')::date AS snapshot_date_utc,
    t.item_id,
    COALESCE(m.name, 'Item_' || t.item_id::text) AS item_name,
    COALESCE(m.category, 'unknown') AS category,
    COUNT(*)::integer AS ticks_count,
    ROUND((PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY t.entry_price))::numeric / 10000.0, 4) AS median_entry_gold,
    ROUND(COALESCE(SUM(t.est_sold_qty::numeric * t.est_sold_vwap::numeric), 0) / 10000.0, 2) AS total_est_turnover_gold
FROM bench.market_ticks_raw AS t
LEFT JOIN public.items_meta AS m
    ON t.item_id = m.item_id
WHERE t.entry_price > 0
  AND t.snapshot_ts >= '{start_14d} 00:00:00+00'::timestamptz
  AND t.snapshot_ts < '{end_date} 00:00:00+00'::timestamptz
GROUP BY 1, 2, 3, 4;
                    """,
                    None,
                ),
                (
                    "СТАЛО (bench.mv_daily_item_stats)",
                    f"""
SELECT
    snapshot_date_utc,
    item_id,
    item_name,
    category,
    ticks_count,
    median_entry_gold,
    total_est_turnover_gold
FROM bench.mv_daily_item_stats
WHERE snapshot_date_utc >= '{start_14d}'::date
  AND snapshot_date_utc < '{end_date}'::date;
                    """,
                    None,
                ),
            ),
            (
                "Кейс 4. Оконная функция (Топ-5 по категориям/дням) + work_mem / Sort",
                "Ранжирование `DENSE_RANK()` поверх всех 194,957 дневных строк `bench.mv_daily_item_stats`: дефолтный `work_mem=4MB` (spill на диск) vs `work_mem=64MB` (сортировка в RAM).",
                (
                    "БЫЛО (work_mem = 4MB, default)",
                    """
WITH ranked AS (
    SELECT
        snapshot_date_utc,
        category,
        item_id,
        item_name,
        median_entry_gold,
        total_est_turnover_gold,
        DENSE_RANK() OVER (
            PARTITION BY category, snapshot_date_utc
            ORDER BY total_est_turnover_gold DESC, item_id ASC
        ) AS rnk
    FROM bench.mv_daily_item_stats
)
SELECT
    snapshot_date_utc,
    category,
    rnk,
    item_id,
    item_name,
    median_entry_gold,
    total_est_turnover_gold
FROM ranked
WHERE rnk <= 5
ORDER BY snapshot_date_utc DESC, category, rnk;
                    """,
                    {"work_mem": "4MB"},
                ),
                (
                    "СТАЛО (work_mem = 64MB, tuned)",
                    """
WITH ranked AS (
    SELECT
        snapshot_date_utc,
        category,
        item_id,
        item_name,
        median_entry_gold,
        total_est_turnover_gold,
        DENSE_RANK() OVER (
            PARTITION BY category, snapshot_date_utc
            ORDER BY total_est_turnover_gold DESC, item_id ASC
        ) AS rnk
    FROM bench.mv_daily_item_stats
)
SELECT
    snapshot_date_utc,
    category,
    rnk,
    item_id,
    item_name,
    median_entry_gold,
    total_est_turnover_gold
FROM ranked
WHERE rnk <= 5
ORDER BY snapshot_date_utc DESC, category, rnk;
                    """,
                    {"work_mem": "64MB"},
                ),
            ),
        ]

        print("[2/3] Запуск 4 парных бенчмарков EXPLAIN (ANALYZE, BUFFERS)...")
        results: list[tuple[str, str, PlanStats, PlanStats]] = []
        for title, desc, before_spec, after_spec in cases_spec:
            b_stats = _run_explain(conn, before_spec[0], before_spec[1], total_parts, before_spec[2])
            a_stats = _run_explain(conn, after_spec[0], after_spec[1], total_parts, after_spec[2])
            if b_stats.actual_rows != a_stats.actual_rows:
                raise RuntimeError(
                    f"Несовпадение числа строк в '{title}': before={b_stats.actual_rows}, after={a_stats.actual_rows}"
                )
            results.append((title, desc, b_stats, a_stats))
            print(
                f"  OK | {title.split('.')[0]}: "
                f"{b_stats.execution_ms:.2f} ms -> {a_stats.execution_ms:.2f} ms "
                f"({b_stats.execution_ms / max(a_stats.execution_ms, 0.001):.1f}x) | rows={a_stats.actual_rows:,}"
            )

        # 3. Формируем local_dwh/benchmark_results.md
        md: list[str] = [
            "# PostgreSQL 16 Local DWH Benchmarks — Было / Стало",
            "",
            f"- **Снято (UTC):** `{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}`",
            f"- **СУБД:** `{pg_version}` (Docker, порт `5434`)",
            f"- **Объём схемы `bench`:** `{total_rows:,}` строк, `{total_parts}` партиций (30 недельных + default)",
            f"- **Конфиг памяти:** `shared_buffers={pg_params.get('shared_buffers')}`, `work_mem={pg_params.get('work_mem')}`, `effective_cache_size={pg_params.get('effective_cache_size')}`, `random_page_cost={pg_params.get('random_page_cost')}`",
            f"- **Опорный предмет:** `{pop_item_name}` (`item_id={pop_item_id}`)",
            "",
            "## Сводная таблица результатов",
            "",
            "| Кейс | План (БЫЛО → СТАЛО) | БЫЛО (ms) | СТАЛО (ms) | Ускорение | Буферы БЫЛО (shared / temp) | Буферы СТАЛО (shared / temp) | Строк |",
            "| :--- | :--- | ---: | ---: | :---: | :--- | :--- | ---: |",
        ]

        for title, _, b, a in results:
            speedup = _format_speedup(b.execution_ms, a.execution_ms)
            short_title = title.split(". ", 1)[1] if ". " in title else title
            md.append(
                f"| {short_title} | `{b.node_summary}` → `{a.node_summary}` | "
                f"{b.execution_ms:.2f} | {a.execution_ms:.2f} | {speedup} | "
                f"`{b.buffers_str}` | `{a.buffers_str}` | {a.actual_rows:,} |"
            )

        md.append("")
        md.append("## Полные планы `EXPLAIN (ANALYZE, BUFFERS)`")
        md.append("")

        for title, desc, b, a in results:
            md.extend(
                [
                    f"### {title}",
                    "",
                    desc,
                    "",
                    f"#### {b.label} — `{b.execution_ms:.2f} ms` (`{b.buffers_str}`)",
                    "",
                    "```sql",
                    b.sql,
                    "```",
                    "",
                    "```text",
                    b.plan_text,
                    "```",
                    "",
                    f"#### {a.label} — `{a.execution_ms:.2f} ms` (`{a.buffers_str}`)",
                    "",
                    "```sql",
                    a.sql,
                    "```",
                    "",
                    "```text",
                    a.plan_text,
                    "```",
                    "",
                ]
            )

        RESULTS_MD_PATH.write_text("\n".join(md), encoding="utf-8")
        print(f"\n[3/3] Отчёт сохранён в {RESULTS_MD_PATH.relative_to(LOCAL_DWH_DIR.parent)}")

        print("\n--- Сводка (Было -> Стало) ---")
        for title, _, b, a in results:
            ratio = b.execution_ms / max(a.execution_ms, 0.001)
            print(f"{title}")
            print(f"  БЫЛО : {b.execution_ms:>8.2f} ms | {b.buffers_str:<46} | {b.node_summary}")
            print(f"  СТАЛО: {a.execution_ms:>8.2f} ms | {a.buffers_str:<46} | {a.node_summary}  [{ratio:.1f}x]")
    finally:
        conn.close()


if __name__ == "__main__":
    main()