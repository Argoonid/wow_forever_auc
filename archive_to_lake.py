import argparse
import asyncio
import logging
import os
import ssl
import subprocess
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import pyarrow as pa
import pyarrow.parquet as pq
from dotenv import load_dotenv
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
)
logger = logging.getLogger("archive_to_lake")

PARQUET_SCHEMA = pa.schema([
    pa.field("id", pa.int64(), nullable=False),
    pa.field("snapshot_id", pa.int32(), nullable=False),
    pa.field("snapshot_ts", pa.timestamp("us", tz="UTC"), nullable=False),
    pa.field("day_of_week", pa.int8(), nullable=False),
    pa.field("hour_of_day", pa.int8(), nullable=False),
    pa.field("source", pa.string(), nullable=False),
    pa.field("item_id", pa.int32(), nullable=False),
    pa.field("min_buyout", pa.int64(), nullable=False),
    pa.field("entry_price", pa.int64(), nullable=False),
    pa.field("wall_price", pa.int64(), nullable=True),
    pa.field("market_value", pa.int64(), nullable=False),
    pa.field("quantity", pa.int32(), nullable=False),
    pa.field("num_auctions", pa.int32(), nullable=False),
    pa.field("cheap_qty", pa.int32(), nullable=False),
    pa.field("gap_qty", pa.int32(), nullable=False),
    pa.field("book_p25_price", pa.int64(), nullable=False),
    pa.field("est_sold_qty", pa.int32(), nullable=False),
    pa.field("est_sold_vwap", pa.int64(), nullable=False),
])


class ArchiveConfig(BaseModel):
    database_url: str = Field(min_length=10)
    lake_repo_dir: Path
    retention_days: int = Field(default=14, ge=1, le=365)
    dry_run: bool = False
    no_delete: bool = False
    no_push: bool = False


def _build_async_engine(raw_url: str) -> AsyncEngine:
    parts = urlsplit(raw_url.strip())
    scheme = "postgresql+asyncpg"
    query_pairs = dict(parse_qsl(parts.query, keep_blank_values=True))
    sslmode = query_pairs.pop("sslmode", None)
    query_pairs.pop("channel_binding", None)

    clean_url = urlunsplit((scheme, parts.netloc, parts.path, urlencode(query_pairs), ""))
    connect_args: dict[str, object] = {"timeout": 30}
    if sslmode in {"require", "verify-ca", "verify-full"} or "neon.tech" in parts.netloc:
        connect_args["ssl"] = ssl.create_default_context()

    return create_async_engine(clean_url, pool_pre_ping=True, connect_args=connect_args)


def _run_git(repo_dir: Path, args: list[str], timeout: int = 120) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed ({res.returncode}): {res.stderr.strip()}")
    return res.stdout.strip()


def _day_bounds_utc(day: date) -> tuple[datetime, datetime]:
    start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    return start, start + timedelta(days=1)


def _partition_path(lake_dir: Path, day: date) -> Path:
    return lake_dir / "data" / "market_ticks" / f"dt={day.isoformat()}" / "market_ticks.parquet"


async def _find_archivable_days(engine: AsyncEngine, cutoff_ts: datetime) -> list[tuple[date, int]]:
    sql = text("""
        SELECT
            (snapshot_ts AT TIME ZONE 'UTC')::date AS dt_utc,
            COUNT(*)::bigint AS row_cnt
        FROM public.market_ticks
        WHERE snapshot_ts < :cutoff_ts
        GROUP BY 1
        ORDER BY 1 ASC
    """)
    async with engine.connect() as conn:
        rows = (await conn.execute(sql, {"cutoff_ts": cutoff_ts})).all()
    return [(r[0], int(r[1])) for r in rows]


async def _export_day_to_parquet(
    engine: AsyncEngine,
    day: date,
    expected_count: int,
    target_path: Path,
) -> tuple[bool, int]:
    """Возвращает (written_new_file, verified_row_count)."""
    if target_path.is_file():
        existing_rows = pq.read_metadata(target_path).num_rows
        if existing_rows == expected_count:
            logger.info("День %s уже в Lake (%d строк совпадают) — пропуск записи.", day, existing_rows)
            return False, existing_rows
        raise RuntimeError(
            f"Конфликт целостности для {day}: в Lake {existing_rows} строк, в Neon {expected_count}. "
            "Остановка без удаления."
        )

    start_ts, end_ts = _day_bounds_utc(day)
    sql = text("""
        SELECT
            id,
            snapshot_id,
            snapshot_ts,
            day_of_week,
            hour_of_day,
            COALESCE(source, 'unknown') AS source,
            item_id,
            COALESCE(min_buyout, 0) AS min_buyout,
            COALESCE(entry_price, 0) AS entry_price,
            wall_price,
            COALESCE(market_value, 0) AS market_value,
            COALESCE(quantity, 0) AS quantity,
            COALESCE(num_auctions, 0) AS num_auctions,
            COALESCE(cheap_qty, 0) AS cheap_qty,
            COALESCE(gap_qty, 0) AS gap_qty,
            COALESCE(book_p25_price, 0) AS book_p25_price,
            COALESCE(est_sold_qty, 0) AS est_sold_qty,
            COALESCE(est_sold_vwap, 0) AS est_sold_vwap
        FROM public.market_ticks
        WHERE snapshot_ts >= :start_ts AND snapshot_ts < :end_ts
        ORDER BY snapshot_ts ASC, id ASC
    """)

    async with engine.connect() as conn:
        rows = (await conn.execute(sql, {"start_ts": start_ts, "end_ts": end_ts})).all()

    if len(rows) != expected_count:
        raise RuntimeError(f"Несовпадение строк для {day}: ожидалось {expected_count}, выгружено {len(rows)}.")

    cols = list(zip(*rows)) if rows else [[] for _ in PARQUET_SCHEMA]
    normalized_ts = [
        ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts.astimezone(timezone.utc)
        for ts in cols[2]
    ]
    arrays = [
        pa.array(normalized_ts if idx == 2 else cols[idx], type=field.type)
        for idx, field in enumerate(PARQUET_SCHEMA)
    ]
    table = pa.Table.from_arrays(arrays, schema=PARQUET_SCHEMA)

    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_suffix(".parquet.tmp")
    pq.write_table(table, tmp_path, compression="zstd", compression_level=9, use_dictionary=True)

    written_rows = pq.read_metadata(tmp_path).num_rows
    if written_rows != expected_count:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(f"Битый Parquet для {day}: записано {written_rows}, ожидалось {expected_count}.")

    tmp_path.replace(target_path)
    size_kb = target_path.stat().st_size / 1024.0
    logger.info("Записан %s: %d строк, %.1f КБ (zstd)", target_path.relative_to(target_path.parents[3]), written_rows, size_kb)
    return True, written_rows


async def _delete_days_from_neon(engine: AsyncEngine, verified_days: list[tuple[date, int]]) -> int:
    total_deleted = 0
    delete_sql = text("""
        DELETE FROM public.market_ticks
        WHERE snapshot_ts >= :start_ts AND snapshot_ts < :end_ts
    """)
    for day, expected_count in verified_days:
        start_ts, end_ts = _day_bounds_utc(day)
        async with engine.begin() as conn:
            res = await conn.execute(delete_sql, {"start_ts": start_ts, "end_ts": end_ts})
            deleted = int(res.rowcount or 0)
            if deleted != expected_count:
                raise RuntimeError(
                    f"Откат удаления за {day}: удалено {deleted}, ожидалось {expected_count}."
                )
        total_deleted += deleted
        logger.info("Удалено из Neon за %s: %d строк.", day, deleted)

    if total_deleted > 0:
        logger.info("Запуск VACUUM ANALYZE public.market_ticks...")
        async with engine.connect() as conn:
            autocommit_conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await autocommit_conn.execute(text("VACUUM ANALYZE public.market_ticks"))
        logger.info("VACUUM ANALYZE завершён.")
    return total_deleted


async def run_archive(cfg: ArchiveConfig) -> None:
    if not (cfg.lake_repo_dir / ".git").exists():
        raise RuntimeError(f"Директория {cfg.lake_repo_dir} не является git-репозиторием.")

    today_utc = datetime.now(timezone.utc).date()
    cutoff_date = today_utc - timedelta(days=cfg.retention_days)
    cutoff_ts = datetime(cutoff_date.year, cutoff_date.month, cutoff_date.day, tzinfo=timezone.utc)

    engine = _build_async_engine(cfg.database_url)
    try:
        candidates = await _find_archivable_days(engine, cutoff_ts)
        if not candidates:
            logger.info("Нет закрытых суток старше %s (retention=%d дн.).", cutoff_date, cfg.retention_days)
            return

        total_rows = sum(cnt for _, cnt in candidates)
        logger.info(
            "Кандидаты на архивацию (< %s UTC): %d дн., всего %d строк.",
            cutoff_date,
            len(candidates),
            total_rows,
        )
        for day, cnt in candidates:
            exists_mark = " [уже в Lake]" if _partition_path(cfg.lake_repo_dir, day).is_file() else ""
            logger.info("  - %s: %d строк%s", day, cnt, exists_mark)

        if cfg.dry_run:
            logger.info("Режим --dry-run: запись, push и удаление пропущены.")
            return

        verified_days: list[tuple[date, int]] = []
        new_files: list[Path] = []
        for day, cnt in candidates:
            target = _partition_path(cfg.lake_repo_dir, day)
            written, verified_cnt = await _export_day_to_parquet(engine, day, cnt, target)
            verified_days.append((day, verified_cnt))
            if written:
                new_files.append(target)

        if new_files:
            rel_paths = [str(p.relative_to(cfg.lake_repo_dir)).replace("\\", "/") for p in new_files]
            _run_git(cfg.lake_repo_dir, ["add", *rel_paths])
            day_span = f"{candidates[0][0]}..{candidates[-1][0]}" if len(candidates) > 1 else str(candidates[0][0])
            msg = f"archive: market_ticks {day_span} ({len(new_files)} files, {total_rows} rows)"
            _run_git(cfg.lake_repo_dir, ["commit", "-m", msg])
            if not cfg.no_push:
                logger.info("Выполняю git push в Data Lake...")
                _run_git(cfg.lake_repo_dir, ["push"])
                logger.info("git push подтверждён.")
            else:
                logger.warning("Флаг --no-push активен: удаление из Neon принудительно отключено.")
                return

        if cfg.no_delete:
            logger.info("Флаг --no-delete активен: данные оставлены в Neon.")
            return

        deleted = await _delete_days_from_neon(engine, verified_days)
        logger.info("Архивация завершена успешно. Вычищено из Neon: %d строк.", deleted)
    finally:
        await engine.dispose()


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Archive closed UTC days of market_ticks to Parquet Lake.")
    parser.add_argument("--lake-dir", type=Path, default=Path(os.getenv("LAKE_REPO_DIR", "../wow-forever-market-lake")))
    parser.add_argument("--retention-days", type=int, default=int(os.getenv("LAKE_RETENTION_DAYS", "14")))
    parser.add_argument("--dry-run", action="store_true", help="Показать дни к выгрузке без изменений.")
    parser.add_argument("--no-delete", action="store_true", help="Выгрузить и запушить в Lake, не удаляя из Neon.")
    parser.add_argument("--no-push", action="store_true", help="Только локальная выгрузка и коммит без push/delete.")
    args = parser.parse_args()

    db_url = os.getenv("MARKET_DATABASE_URL", "")
    cfg = ArchiveConfig(
        database_url=db_url,
        lake_repo_dir=args.lake_dir.resolve(),
        retention_days=args.retention_days,
        dry_run=args.dry_run,
        no_delete=args.no_delete,
        no_push=args.no_push,
    )
    asyncio.run(run_archive(cfg))


if __name__ == "__main__":
    main()