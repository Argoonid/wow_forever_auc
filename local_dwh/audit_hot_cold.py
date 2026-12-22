import argparse
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import psycopg2
from dotenv import load_dotenv

try:
    import pyarrow.parquet as pq
except ImportError:
    pq = None

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def connect_neon() -> psycopg2.extensions.connection:
    load_dotenv(Path(".env"))
    raw = os.environ["MARKET_DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    if "ssl=" in raw and "sslmode=" not in raw:
        raw = raw.replace("ssl=", "sslmode=")
    return psycopg2.connect(raw, connect_timeout=15)


def resolve_lake_dir(explicit: str | None) -> Path | None:
    if explicit:
        p = Path(explicit).resolve()
        return p if p.exists() else None
    candidates = [
        Path("../lake"),
        Path("../wow-forever-market-lake"),
        Path("lake"),
        Path("wow-forever-market-lake"),
    ]
    for cand in candidates:
        if cand.exists() and list(cand.rglob("*.parquet")):
            return cand.resolve()
    return None


def audit_hot_neon(conn) -> tuple[dict[str, dict], dict[str, dict]]:
    hot_by_day: dict[str, dict] = {}
    mart_by_day: dict[str, dict] = {}

    with conn.cursor() as cur:
        cur.execute("SELECT pg_size_pretty(pg_database_size(current_database())), NOW() AT TIME ZONE 'UTC';")
        db_size, now_utc = cur.fetchone()
        print(f"=== [1/4] HOT NEON OVERVIEW | size={db_size} | server_utc={now_utc:%Y-%m-%d %H:%M:%S} ===")

        print("\n-- Indexes & Unique Constraints --")
        cur.execute("""
            SELECT
                ns.nspname || '.' || tbl.relname AS tbl,
                idx.relname AS idx_name,
                i.indisunique,
                i.indisvalid,
                pg_get_indexdef(i.indexrelid)
            FROM pg_index i
            JOIN pg_class idx ON idx.oid = i.indexrelid
            JOIN pg_class tbl ON tbl.oid = i.indrelid
            JOIN pg_namespace ns ON ns.oid = tbl.relnamespace
            WHERE (ns.nspname = 'public' AND tbl.relname IN ('market_ticks', 'snapshot_runs', 'items_meta'))
               OR (ns.nspname = 'marts' AND tbl.relname IN ('mart_daily_item_liquidity', 'mart_abc_xyz_items', 'mart_price_anomalies'))
            ORDER BY 1, 2;
        """)
        for tbl, idx_name, is_uniq, is_valid, idx_def in cur.fetchall():
            flag = "OK" if is_valid else "INVALID!"
            uniq = "UNIQUE" if is_uniq else "INDEX "
            print(f"  [{flag}] {uniq} | {tbl:<32} | {idx_name}")
            if not is_valid:
                print(f"         DEF: {idx_def}")

        print("\n-- Integrity & Duplicate Checks (public.market_ticks) --")
        cur.execute("""
            SELECT
                COUNT(*) AS total_rows,
                COUNT(*) FILTER (WHERE item_id IS NULL OR snapshot_id IS NULL OR snapshot_ts IS NULL) AS null_keys,
                COUNT(*) FILTER (WHERE min_buyout <= 0 OR entry_price <= 0) AS non_pos_prices,
                COUNT(*) FILTER (WHERE entry_price < min_buyout) AS price_inversion,
                COUNT(*) FILTER (WHERE quantity < 0 OR num_auctions < 0 OR est_sold_qty < 0) AS neg_qty,
                COUNT(*) FILTER (WHERE entry_price > 2147483647 OR min_buyout > 2147483647) AS over_int32,
                MIN(snapshot_ts),
                MAX(snapshot_ts)
            FROM public.market_ticks;
        """)
        total, null_k, non_pos, inv, neg_q, over32, min_ts, max_ts = cur.fetchone()
        lag_min = (datetime.now(timezone.utc) - max_ts).total_seconds() / 60 if max_ts else -1
        print(f"  rows={total:,} | window={min_ts} .. {max_ts} | lag={lag_min:.1f} min")
        print(f"  null_keys={null_k} | non_pos_prices={non_pos} | price_inversion={inv} | neg_qty={neg_q} | bigint(>int32)={over32}")

        dup_queries = {
            "market_ticks dup (snapshot_id, item_id)": "SELECT COUNT(*) FROM (SELECT 1 FROM public.market_ticks GROUP BY snapshot_id, item_id HAVING COUNT(*) > 1) t",
            "market_ticks dup (snapshot_ts, item_id)": "SELECT COUNT(*) FROM (SELECT 1 FROM public.market_ticks GROUP BY snapshot_ts, item_id HAVING COUNT(*) > 1) t",
            "market_ticks orphan item_id": "SELECT COUNT(*) FROM public.market_ticks t LEFT JOIN public.items_meta m ON m.item_id = t.item_id WHERE m.item_id IS NULL",
            "market_ticks orphan snapshot_id": "SELECT COUNT(*) FROM public.market_ticks t LEFT JOIN public.snapshot_runs s ON s.id = t.snapshot_id WHERE s.id IS NULL",
            "mart_daily_item_liquidity dup key": "SELECT COUNT(*) FROM (SELECT 1 FROM marts.mart_daily_item_liquidity GROUP BY snapshot_date_utc, item_id HAVING COUNT(*) > 1) t",
            "mart_abc_xyz_items dup item_id": "SELECT COUNT(*) FROM (SELECT 1 FROM marts.mart_abc_xyz_items GROUP BY item_id HAVING COUNT(*) > 1) t",
            "mart_price_anomalies dup key": "SELECT COUNT(*) FROM (SELECT 1 FROM marts.mart_price_anomalies GROUP BY snapshot_date_utc, item_id HAVING COUNT(*) > 1) t",
        }
        for label, sql in dup_queries.items():
            cur.execute(sql)
            cnt = cur.fetchone()[0]
            status = "OK" if cnt == 0 else "ALERT"
            print(f"  [{status:<5}] {label:<42}: {cnt}")

        print("\n-- Hot Daily Breakdown (public.market_ticks) --")
        cur.execute("""
            SELECT
                (snapshot_ts AT TIME ZONE 'UTC')::date AS dt,
                COUNT(*) AS rows_cnt,
                COUNT(DISTINCT snapshot_id) AS snaps,
                MIN(snapshot_id),
                MAX(snapshot_id)
            FROM public.market_ticks
            GROUP BY 1
            ORDER BY 1;
        """)
        for dt, rows_cnt, snaps, min_sid, max_sid in cur.fetchall():
            hot_by_day[str(dt)] = {"rows": rows_cnt, "snaps": snaps, "min_sid": min_sid, "max_sid": max_sid}
            print(f"  {dt} | snaps={snaps:>2} | rows={rows_cnt:>7,} | snap_id={min_sid}..{max_sid}")

        cur.execute("""
            SELECT snapshot_date_utc, COUNT(*), MAX(active_hours_count), ROUND(SUM(total_est_turnover_gold)::numeric, 0)
            FROM marts.mart_daily_item_liquidity
            GROUP BY 1
            ORDER BY 1;
        """)
        for dt, items_cnt, max_h, turnover in cur.fetchall():
            mart_by_day[str(dt)] = {"items": items_cnt, "max_hours": max_h, "turnover": turnover}

        print("\n-- Sample Slices (Hot & Marts) --")
        cur.execute("SELECT * FROM public.snapshot_runs ORDER BY id DESC LIMIT 5;")
        sr_cols = [d[0] for d in cur.description]
        print(f"  snapshot_runs latest 5 ({', '.join(sr_cols)}):")
        for row in cur.fetchall():
            print("   ", row)

        cur.execute("""
            SELECT snapshot_id, snapshot_ts, item_id, min_buyout, entry_price, quantity, est_sold_qty
            FROM public.market_ticks
            ORDER BY snapshot_ts DESC, entry_price DESC
            LIMIT 3;
        """)
        print("  market_ticks latest top-3 by entry_price (copper):")
        for row in cur.fetchall():
            print("   ", row)

        cur.execute("""
            SELECT snapshot_date_utc, item_id, item_name, ticks_count, median_entry_gold, total_est_sold_qty, total_est_turnover_gold
            FROM marts.mart_daily_item_liquidity
            ORDER BY snapshot_date_utc DESC, total_est_turnover_gold DESC
            LIMIT 3;
        """)
        print("  mart_daily_item_liquidity latest top-3 by turnover:")
        for row in cur.fetchall():
            print("   ", row)

    return hot_by_day, mart_by_day


def audit_cold_lake(lake_dir: Path | None) -> dict[str, dict]:
    cold_by_day: dict[str, dict] = {}
    print(f"\n=== [2/4] COLD PARQUET LAKE | path={lake_dir} ===")
    if not lake_dir:
        print("  [WARN] Parquet lake directory not found locally. Pass --lake-dir <path>.")
        return cold_by_day
    if pq is None:
        print("  [WARN] pyarrow is not installed in this venv.")
        return cold_by_day

    files = sorted(lake_dir.rglob("*.parquet"))
    if not files:
        print("  [WARN] No .parquet files found.")
        return cold_by_day

    schema_signatures: dict[tuple, list[str]] = {}
    latest_sample = None

    for f in files:
        dt_part = next((p.split("=", 1)[1] for p in f.parts if p.startswith("dt=")), f.stem)
        pf = pq.ParquetFile(f)
        schema = pf.schema_arrow
        sig = tuple((field.name, str(field.type)) for field in schema)
        schema_signatures.setdefault(sig, []).append(dt_part)

        cols_to_read = [c for c in ("snapshot_id", "snapshot_ts", "item_id", "min_buyout", "entry_price", "quantity") if c in schema.names]
        tbl = pf.read(columns=cols_to_read)
        data = tbl.to_pydict()

        rows_cnt = tbl.num_rows
        sids = data.get("snapshot_id", [])
        tss = data.get("snapshot_ts", [])
        iids = data.get("item_id", [])
        mbs = data.get("min_buyout", [])
        eps = data.get("entry_price", [])

        snaps = len({x for x in sids if x is not None}) if sids else 0
        dup_si = (rows_cnt - len(set(zip(sids, iids)))) if (sids and iids) else 0
        dup_ti = (rows_cnt - len(set(zip(tss, iids)))) if (tss and iids) else 0
        bad_p = sum(1 for mb, ep in zip(mbs, eps) if mb is None or mb <= 0 or ep is None or ep <= 0) if (mbs and eps) else 0
        size_kb = f.stat().st_size / 1024

        cold_by_day[dt_part] = {
            "rows": rows_cnt,
            "snaps": snaps,
            "dup_si": dup_si,
            "dup_ti": dup_ti,
            "bad_p": bad_p,
            "size_kb": size_kb,
        }
        latest_sample = (dt_part, cols_to_read, tbl.slice(0, 3).to_pylist())

    print(f"  Partitions: {len(cold_by_day)} | total_rows={sum(v['rows'] for v in cold_by_day.values()):,} | total_size={sum(v['size_kb'] for v in cold_by_day.values())/1024:.2f} MB")
    print(f"  Distinct Arrow schemas across lake: {len(schema_signatures)}")
    if len(schema_signatures) > 1:
        print("  [ALERT] Schema drift detected between partitions!")
        for idx, (sig, dts) in enumerate(schema_signatures.items(), 1):
            price_types = {k: v for k, v in sig if "price" in k or "buyout" in k or "vwap" in k or "value" in k}
            print(f"    Schema #{idx} ({len(dts)} files, e.g. {dts[0]}..{dts[-1]}): {price_types}")

    issues = [(dt, v) for dt, v in cold_by_day.items() if v["dup_si"] or v["dup_ti"] or v["bad_p"]]
    print(f"  Partitions with duplicates/bad prices: {len(issues)}")
    for dt, v in issues[:10]:
        print(f"    [ALERT] {dt}: dup_snap_item={v['dup_si']} dup_ts_item={v['dup_ti']} bad_price={v['bad_p']}")

    if latest_sample:
        dt_part, sample_cols, sample_rows = latest_sample
        print(f"\n-- Sample Slice (Newest Cold Partition dt={dt_part}) --")
        print("  " + " | ".join(sample_cols))
        for row in sample_rows:
            print("  " + " | ".join(str(row.get(c)) for c in sample_cols))

    return cold_by_day


def reconcile(hot: dict[str, dict], cold: dict[str, dict], marts: dict[str, dict]) -> None:
    print("\n=== [3/4] CROSS-LAYER RECONCILIATION (COLD vs HOT vs MARTS) ===")
    all_dates = sorted(set(hot) | set(cold) | set(marts))
    if not all_dates:
        print("  No dates to compare.")
        return

    parsed = []
    for d in all_dates:
        try:
            parsed.append(date.fromisoformat(d))
        except ValueError:
            pass
    if parsed:
        cur_d = min(parsed)
        end_d = max(parsed)
        gaps = []
        present = set(parsed)
        while cur_d <= end_d:
            if cur_d not in present:
                gaps.append(cur_d.isoformat())
            cur_d = date.fromordinal(cur_d.toordinal() + 1)
        print(f"  Calendar span: {min(parsed)} .. {max(parsed)} | Missing dates: {gaps if gaps else 'None'}")

    print(f"\n  {'DATE':<10} | {'COLD rows (snaps)':<19} | {'HOT rows (snaps)':<19} | {'MART items (hrs)':<18} | STATUS")
    print("  " + "-" * 88)
    for dt in all_dates:
        c = cold.get(dt)
        h = hot.get(dt)
        m = marts.get(dt)
        c_str = f"{c['rows']:>7,} ({c['snaps']:>2})" if c else "      - (-)"
        h_str = f"{h['rows']:>7,} ({h['snaps']:>2})" if h else "      - (-)"
        m_str = f"{m['items']:>6,} ({m['max_hours']:>2}h)" if m else "     - (-)"

        notes = []
        if c and h:
            if c["rows"] != h["rows"] or c["snaps"] != h["snaps"]:
                notes.append("COLD!=HOT")
            else:
                notes.append("SYNC_OK")
        elif h and not c:
            notes.append("HOT_ONLY")
        elif c and not h:
            notes.append("ARCHIVED")
        if not m:
            notes.append("NO_MART")
        if m and m["max_hours"] < 18:
            notes.append("PARTIAL_DAY")

        print(f"  {dt:<10} | {c_str:<19} | {h_str:<19} | {m_str:<18} | {', '.join(notes)}")

    print("\n=== [4/4] AUDIT DONE ===")


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit Hot Neon DB vs Cold Parquet Lake vs dbt Marts")
    parser.add_argument("--lake-dir", default=None, help="Path to local Parquet lake repository")
    args = parser.parse_args()

    conn = connect_neon()
    try:
        hot_by_day, mart_by_day = audit_hot_neon(conn)
    finally:
        conn.close()

    lake_dir = resolve_lake_dir(args.lake_dir)
    cold_by_day = audit_cold_lake(lake_dir)
    reconcile(hot_by_day, cold_by_day, mart_by_day)


if __name__ == "__main__":
    main()