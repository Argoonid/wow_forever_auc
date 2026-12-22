import asyncio
from collections import defaultdict

import httpx
from sqlalchemy import select

from database import async_session_factory, market_engine
from models import ItemMeta
from sources.blizzard_forever import BlizzardForeverSource

# Фактический вес из замера Neon после Этапа 1: 151 МБ / 613 363 строк ≈ 258 байт/строку
BYTES_PER_ROW_NEON = 260
BYTES_PER_ROW_LAKE = 18


async def probe() -> None:
    source = BlizzardForeverSource()

    async with async_session_factory() as session:
        known_ids = set((await session.execute(select(ItemMeta.item_id))).scalars().all())

    async with httpx.AsyncClient() as client:
        token = await source._get_token(client)
        house_id = await source._discover_active_house(client, token)
        headers = {"Authorization": f"Bearer {token}", "Accept-Encoding": "gzip"}

        comm_url = f"{source.api_base}/data/wow/ruleset/{source.ruleset_id}/auctions/{house_id}/commodities"
        reg_url = f"{source.api_base}/data/wow/ruleset/{source.ruleset_id}/auctions/{house_id}"

        r_comm, r_reg = await asyncio.gather(
            client.get(comm_url, params={"namespace": source.namespace}, headers=headers, timeout=45.0),
            client.get(reg_url, params={"namespace": source.namespace}, headers=headers, timeout=45.0),
        )
        r_comm.raise_for_status()
        r_reg.raise_for_status()

        comm_aucs = r_comm.json().get("auctions") or []
        reg_aucs = r_reg.json().get("auctions") or []

    comm_counts: dict[int, int] = defaultdict(int)
    for row in comm_aucs:
        iid = int((row.get("item") or {}).get("id") or 0)
        unit_p = int(row.get("unit_price") or 0) or int(row.get("buyout") or 0)
        if iid > 0 and unit_p > 0:
            comm_counts[iid] += 1

    reg_counts: dict[int, int] = defaultdict(int)
    for row in reg_aucs:
        iid = int((row.get("item") or {}).get("id") or 0)
        buyout = int(row.get("buyout") or 0)
        if iid > 0 and buyout > 0:
            reg_counts[iid] += 1

    comm_ids = set(comm_counts)
    reg_all_ids = set(reg_counts)
    reg_ge2_ids = {iid for iid, cnt in reg_counts.items() if cnt >= 2}
    reg_ge3_ids = {iid for iid, cnt in reg_counts.items() if cnt >= 3}

    tiers = [
        ("A. Только все commodities (100% сырья/расходников)", comm_ids),
        ("B. Все commodities + regular (>= 3 лотов)", comm_ids | reg_ge3_ids),
        ("C. Все commodities + regular (>= 2 лотов)", comm_ids | reg_ge2_ids),
        ("D. Абсолютно весь рынок (commodities + все regular)", comm_ids | reg_all_ids),
    ]

    print(f"House #{house_id} | raw lots: commodities={len(comm_aucs):,}, regular={len(reg_aucs):,}")
    print(f"Уникальных item_id: commodities={len(comm_ids):,}, regular={len(reg_all_ids):,} | уже в items_meta={len(known_ids):,}\n")

    header = f"{'Режим':<53} | {'Поз/ч':>6} | {'Новых':>6} | {'Строк/д':>8} | {'Neon 7д':>8} | {'Neon 14д':>8} | {'Lake/мес':>8}"
    print(header)
    print("-" * len(header))

    for label, ids in tiers:
        n_hr = len(ids)
        n_new = len(ids - known_ids)
        rows_day = n_hr * 24
        mb_7d = (rows_day * 7 * BYTES_PER_ROW_NEON) / (1024 * 1024)
        mb_14d = (rows_day * 14 * BYTES_PER_ROW_NEON) / (1024 * 1024)
        lake_mo = (rows_day * 30 * BYTES_PER_ROW_LAKE) / (1024 * 1024)
        print(
            f"{label:<53} | {n_hr:>6,} | {n_new:>6,} | {rows_day:>8,} | "
            f"{mb_7d:>6.0f}MB | {mb_14d:>6.0f}MB | {lake_mo:>6.1f}MB"
        )


async def main() -> None:
    try:
        await probe()
    finally:
        await market_engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())