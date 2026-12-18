import asyncio
import json
import logging
import re
import zlib
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import httpx
from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from config import settings
from database import async_session_factory
from models import CollectorState, ItemMeta, MarketTick

logger = logging.getLogger("source.blizzard")

MIN_AUTO_ADD_PRICE_COPPER = 80
_DIAG_WATCH_IDS = (7067, 13463, 13464, 13466)
_TL_PACK = {"SHORT": "S", "MEDIUM": "M", "LONG": "L", "VERY_LONG": "V"}


class BlizzardForeverSource:
    """Прямой коннектор к официальному Game Data API Blizzard для WoW: Forever (v4 + persistent tape)."""

    def __init__(self) -> None:
        self.region = getattr(settings, "BNET_REGION", "eu").strip().lower()
        self.ruleset_id = int(getattr(settings, "BNET_RULESET_ID", 1))
        self.house_id = int(getattr(settings, "BNET_HOUSE_ID", 0))
        self.namespace = f"dynamic-forever-{self.region}"
        self.static_namespace = f"static-forever-{self.region}"
        self.api_base = f"https://{self.region}.api.blizzard.com"
        self.oauth_url = "https://oauth.battle.net/token"

        self._access_token: str | None = None
        self._token_expires_at: float = 0.0
        self._last_modified_header: str | None = None
        self._last_snapshot_ts: datetime | None = None
        self._commodity_mode: str = "house_commodities"

        # Память прошлого часа для синтетической ленты сделок: auction_id -> (item_id, unit_price, qty, time_left)
        self._prev_lots: dict[int, tuple[int, int, int, str]] = {}
        self._prev_entries: dict[int, int] = {}
        self._prev_lots_ts: datetime | None = None
        self._logged_sample_lot: bool = False

    def _tape_state_key(self) -> str:
        return f"blizz_lots_r{self.ruleset_id}_h{self.house_id}"

    async def _load_tape_state(self) -> None:
        """Подгружает лоты прошлого часа из Neon при холодном старте (GitHub Actions / перезапуск)."""
        if self._prev_lots_ts is not None:
            return
        try:
            async with async_session_factory() as session:
                row = await session.get(CollectorState, self._tape_state_key())
                if not row or not row.payload:
                    return
                raw = json.loads(zlib.decompress(row.payload).decode("utf-8"))
                ts = row.snapshot_ts if row.snapshot_ts.tzinfo else row.snapshot_ts.replace(tzinfo=timezone.utc)
                self._prev_lots_ts = ts
                self._prev_entries = {int(k): int(v) for k, v in (raw.get("e") or {}).items()}
                self._prev_lots = {
                    int(aid): (int(iid), int(p), int(q), str(tl))
                    for aid, iid, p, q, tl in (raw.get("l") or [])
                }
                logger.info(
                    "Лента сделок: загружено состояние прошлого часа из Neon (%s, лотов: %d).",
                    ts.isoformat(),
                    len(self._prev_lots),
                )
        except Exception as exc:
            logger.warning("Не удалось загрузить collector_state (работаем без ленты на этом шаге): %s", exc)

    async def _save_tape_state(
        self,
        snapshot_ts: datetime,
        cur_lots: dict[int, tuple[int, int, int, str]],
        cur_entries: dict[int, int],
        keep_item_ids: set[int],
    ) -> None:
        """Сохраняет компактный сжатый срез лотов текущего часа поверх одной строки в Neon."""
        if bool(getattr(settings, "MARKET_READ_ONLY", False)):
            return
        try:
            compact_lots = []
            compact_entries: dict[str, int] = {}
            for iid in keep_item_ids:
                ep = cur_entries.get(iid, 0)
                if ep > 0:
                    compact_entries[str(iid)] = ep

            for aid, (iid, unit_p, qty, tl) in cur_lots.items():
                if iid not in keep_item_ids:
                    continue
                ep = cur_entries.get(iid, 0)
                # Отсекаем тролль-лоты дороже x2 от входа — реальных выкупов там нет
                if ep > 0 and unit_p > ep * 2:
                    continue
                compact_lots.append([aid, iid, unit_p, qty, _TL_PACK.get(tl, tl[:1])])

            blob = zlib.compress(
                json.dumps({"e": compact_entries, "l": compact_lots}, separators=(",", ":")).encode("utf-8"),
                level=6,
            )
            state_key = self._tape_state_key()
            async with async_session_factory() as session:
                row = await session.get(CollectorState, state_key)
                if row is None:
                    session.add(
                        CollectorState(
                            state_key=state_key,
                            snapshot_ts=snapshot_ts,
                            payload=blob,
                        )
                    )
                else:
                    row.snapshot_ts = snapshot_ts
                    row.payload = blob
                    row.updated_at = datetime.now(timezone.utc)
                await session.commit()
            logger.info(
                "Лента сделок: сохранено состояние %s (%d лотов, %.1f КБ в Neon).",
                state_key,
                len(compact_lots),
                len(blob) / 1024.0,
            )
        except Exception as exc:
            logger.warning("Не удалось сохранить collector_state: %s", exc)

    async def _get_token(self, client: httpx.AsyncClient, force_refresh: bool = False) -> str:
        now_ts = datetime.now(timezone.utc).timestamp()
        if not force_refresh and self._access_token and now_ts < (self._token_expires_at - 120):
            return self._access_token

        client_id = settings.BNET_CLIENT_ID.strip()
        client_secret = settings.BNET_CLIENT_SECRET.strip()
        if not client_id or not client_secret:
            raise RuntimeError("В .env не заполнены BNET_CLIENT_ID и BNET_CLIENT_SECRET")

        resp = await client.post(
            self.oauth_url,
            auth=(client_id, client_secret),
            data={"grant_type": "client_credentials"},
            timeout=20.0,
        )
        resp.raise_for_status()
        payload = resp.json()
        self._access_token = payload["access_token"]
        self._token_expires_at = now_ts + float(payload.get("expires_in", 86400))
        logger.info("Blizzard OAuth2: токен успешно получен.")
        return self._access_token

    @staticmethod
    def _extract_house_ids(index_payload: dict) -> list[int]:
        ids: list[int] = []
        houses = index_payload.get("houses") or index_payload.get("auctions") or []
        for h in houses:
            if isinstance(h, int):
                ids.append(h)
            elif isinstance(h, dict):
                if "id" in h:
                    ids.append(int(h["id"]))
                else:
                    href = (h.get("key") or {}).get("href") or h.get("href") or ""
                    m = re.search(r"/auctions/(\d+)", href)
                    if m:
                        ids.append(int(m.group(1)))
        return sorted(set(ids))

    async def _discover_active_house(self, client: httpx.AsyncClient, token: str) -> int:
        if self.house_id > 0:
            return self.house_id

        headers = {"Authorization": f"Bearer {token}", "Accept-Encoding": "gzip"}
        index_urls = [
            f"{self.api_base}/data/wow/ruleset/{self.ruleset_id}/auctions/index",
            f"{self.api_base}/data/wow/ruleset/{self.ruleset_id}/auctions/",
        ]

        candidate_ids: list[int] = []
        for url in index_urls:
            resp = await client.get(url, params={"namespace": self.namespace}, headers=headers, timeout=20.0)
            if resp.status_code == 200:
                data = resp.json()
                candidate_ids = self._extract_house_ids(data)
                if candidate_ids:
                    logger.info(f"Blizzard Forever: найдены houseId в индексе: {candidate_ids}")
                    break

        if not candidate_ids:
            candidate_ids = [110, 111, 113, 114, 116, 117, 119, 120, 121, 122, 123, 124, 125]

        best_house = 0
        best_count = -1
        best_mode = "house_commodities"

        reg_comm_url = f"{self.api_base}/data/wow/auctions/commodities"
        r_reg = await client.get(reg_comm_url, params={"namespace": self.namespace}, headers=headers, timeout=30.0)
        if r_reg.status_code == 200:
            reg_aucs = r_reg.json().get("auctions") or []
            if len(reg_aucs) > 0:
                best_count = len(reg_aucs)
                best_mode = "regional_commodities"

        for hid in candidate_ids:
            if best_mode != "regional_commodities":
                comm_url = f"{self.api_base}/data/wow/ruleset/{self.ruleset_id}/auctions/{hid}/commodities"
                r = await client.get(comm_url, params={"namespace": self.namespace}, headers=headers, timeout=25.0)
                if r.status_code == 200:
                    aucs = r.json().get("auctions") or []
                    if len(aucs) > best_count:
                        best_count = len(aucs)
                        best_house = hid
                        best_mode = "house_commodities"

            if best_count <= 0:
                auc_url = f"{self.api_base}/data/wow/ruleset/{self.ruleset_id}/auctions/{hid}"
                r_all = await client.get(auc_url, params={"namespace": self.namespace}, headers=headers, timeout=25.0)
                if r_all.status_code == 200:
                    aucs = r_all.json().get("auctions") or []
                    if len(aucs) > best_count:
                        best_count = len(aucs)
                        best_house = hid
                        best_mode = "combined_house"

        if best_count <= 0:
            raise RuntimeError(f"Не удалось найти активные лоты в namespace={self.namespace}")

        self.house_id = best_house if best_house > 0 else candidate_ids[0]
        self._commodity_mode = best_mode
        logger.info(f"Blizzard Forever: режим='{best_mode}', houseId={self.house_id} ({best_count} лотов).")
        return self.house_id

    async def _get_with_retry(
        self,
        client: httpx.AsyncClient,
        url: str,
        params: dict[str, str],
        extra_headers: dict[str, str] | None = None,
        timeout: float = 45.0,
        max_attempts: int = 4,
    ) -> httpx.Response:
        token = await self._get_token(client)
        last_resp: httpx.Response | None = None

        for attempt in range(max_attempts):
            headers = {"Authorization": f"Bearer {token}", "Accept-Encoding": "gzip"}
            if extra_headers:
                headers.update(extra_headers)

            try:
                resp = await client.get(url, params=params, headers=headers, timeout=timeout)
            except httpx.TransportError as exc:
                if attempt == max_attempts - 1:
                    raise
                wait_sec = float(2 ** (attempt + 1))
                logger.warning("Blizzard API сетевой сбой (%s) — повтор через %.1fs.", exc, wait_sec)
                await asyncio.sleep(wait_sec)
                continue

            last_resp = resp
            if resp.status_code == 401 and attempt < max_attempts - 1:
                token = await self._get_token(client, force_refresh=True)
                continue

            if resp.status_code in (429, 502, 503, 504) and attempt < max_attempts - 1:
                retry_after = resp.headers.get("Retry-After")
                try:
                    wait_sec = float(retry_after) if retry_after else float(2 ** (attempt + 1))
                except ValueError:
                    wait_sec = float(2 ** (attempt + 1))
                wait_sec = min(max(wait_sec, 1.5), 30.0)
                logger.warning(
                    "Blizzard API HTTP %d (%s) — пауза %.1fs перед повтором (%d/%d).",
                    resp.status_code,
                    url.rsplit("/", 1)[-1],
                    wait_sec,
                    attempt + 1,
                    max_attempts,
                )
                await asyncio.sleep(wait_sec)
                continue

            return resp

        assert last_resp is not None
        return last_resp

    async def _fetch_single_item_meta(
        self,
        client: httpx.AsyncClient,
        token: str,
        item_id: int,
        sem: asyncio.Semaphore,
        stop_event: asyncio.Event,
    ) -> dict | None:
        if stop_event.is_set():
            return None
        headers = {"Authorization": f"Bearer {token}", "Accept-Encoding": "gzip"}
        async with sem:
            if stop_event.is_set():
                return None
            result: dict[str, object] = {
                "item_id": item_id,
                "name": None,
                "sell_price": None,
                "max_stack": None,
                "icon_url": None,
                "not_found": False,
                "rate_limited": False,
            }
            try:
                r, rm = await asyncio.gather(
                    client.get(
                        f"{self.api_base}/data/wow/item/{item_id}",
                        params={"namespace": self.static_namespace, "locale": "ru_RU"},
                        headers=headers,
                        timeout=15.0,
                    ),
                    client.get(
                        f"{self.api_base}/data/wow/media/item/{item_id}",
                        params={"namespace": self.static_namespace},
                        headers=headers,
                        timeout=15.0,
                    ),
                    return_exceptions=True,
                )

                r_status = None if isinstance(r, Exception) else r.status_code
                rm_status = None if isinstance(rm, Exception) else rm.status_code

                if r_status == 429 or rm_status == 429:
                    result["rate_limited"] = True
                    stop_event.set()
                    return result

                if r_status == 404:
                    result["not_found"] = True
                elif r_status == 200:
                    data = r.json()
                    name = data.get("name")
                    if isinstance(name, dict):
                        name = name.get("ru_RU") or name.get("en_US")
                    if name:
                        result["name"] = str(name)
                    if data.get("sell_price") is not None:
                        result["sell_price"] = int(data["sell_price"])
                    if data.get("max_count"):
                        result["max_stack"] = int(data["max_count"])

                if rm_status == 200:
                    for a in rm.json().get("assets") or []:
                        if a.get("key") == "icon" and a.get("value"):
                            result["icon_url"] = str(a["value"])
                            break
            except Exception:
                return None
            finally:
                await asyncio.sleep(0.15)
            return result

    async def resolve_unknown_items(
        self, client: httpx.AsyncClient, token: str, limit: int = 60, include_non_http_icons: bool = False
    ) -> int:
        now_utc = datetime.now(timezone.utc)
        async with async_session_factory() as session:
            conds = [
                ItemMeta.name.like("Item_%"),
                ItemMeta.icon_name.is_(None),
                ItemMeta.icon_name == "",
                ItemMeta.icon_name == "inv_misc_questionmark",
            ]
            if include_non_http_icons:
                conds.append(~ItemMeta.icon_name.like("http%"))

            stmt = (
                select(ItemMeta)
                .where(
                    or_(*conds),
                    or_(ItemMeta.meta_retry_after.is_(None), ItemMeta.meta_retry_after <= now_utc),
                )
                .limit(limit)
            )
            rows = list((await session.execute(stmt)).scalars().all())
            if not rows:
                return 0

            sem = asyncio.Semaphore(4)
            stop_event = asyncio.Event()
            tasks = [self._fetch_single_item_meta(client, token, r.item_id, sem, stop_event) for r in rows]
            fetched = await asyncio.gather(*tasks)

            by_id = {r.item_id: r for r in rows}
            updated = 0
            deferred = 0
            rate_limited = 0
            dirty = False

            for res in fetched:
                if not res:
                    continue
                if res["rate_limited"]:
                    rate_limited += 1
                    continue
                meta = by_id.get(res["item_id"])
                if not meta:
                    continue
                if res["not_found"]:
                    meta.meta_retry_after = now_utc + timedelta(days=7)
                    deferred += 1
                    dirty = True
                    continue

                changed = False
                if res["name"] and (meta.name.startswith("Item_") or not meta.meta_resolved):
                    meta.name = str(res["name"])
                    changed = True
                if res["sell_price"] is not None and int(res["sell_price"]) > 0:
                    meta.vendor_sell_price = int(res["sell_price"])
                    changed = True
                if res["max_stack"]:
                    meta.max_stack = int(res["max_stack"])
                if res["icon_url"]:
                    meta.icon_name = str(res["icon_url"])
                    changed = True
                if changed:
                    meta.meta_resolved = True
                    meta.meta_retry_after = None
                    updated += 1
                    dirty = True

            if dirty:
                await session.commit()
            if updated > 0 or deferred > 0 or rate_limited > 0:
                logger.info(
                    "Blizzard Static API: обновлено %d/%d (404 отложено: %d, 429 стоп: %d).",
                    updated,
                    len(rows),
                    deferred,
                    rate_limited,
                )
            return updated

    async def backfill_missing_meta(self, limit: int = 600) -> int:
        """Разовая пакетная починка всех битых иконок и безымянных предметов в базе."""
        async with httpx.AsyncClient() as client:
            token = await self._get_token(client)
            return await self.resolve_unknown_items(client, token, limit=limit, include_non_http_icons=True)

    @staticmethod
    def _analyze_commodity_book(
        lots: list[tuple[int, int]],
    ) -> tuple[int, int, int, int, int, int, int, int]:
        """
        Разбирает геометрию стакана:
        (min_buyout, entry_price, wall_price, total_qty, num_auctions, cheap_qty, gap_qty, book_p25_price)
        """
        lots.sort(key=lambda x: x[0])
        min_buyout = lots[0][0]
        num_auctions = len(lots)

        levels: list[tuple[int, int]] = []
        total_qty = 0
        for price, qty in lots:
            total_qty += qty
            if levels and levels[-1][0] == price:
                levels[-1] = (price, levels[-1][1] + qty)
            else:
                levels.append((price, qty))

        entry_price = min_buyout
        cum_qty = 0
        target_depth = min(5, max(1, total_qty))
        for price, lvl_qty in levels:
            cum_qty += lvl_qty
            if cum_qty >= target_depth:
                entry_price = price
                break

        book_p25_price = entry_price
        p25_target = max(1, int(total_qty * 0.25))
        cum_p25 = 0
        for price, lvl_qty in levels:
            cum_p25 += lvl_qty
            if cum_p25 >= p25_target:
                book_p25_price = price
                break

        lower_levels = levels[: max(1, int(len(levels) * 0.60))]
        wall_price = max(lower_levels, key=lambda x: x[1])[0] if lower_levels else entry_price

        cheap_cap = int(entry_price * 1.05)
        wall_floor = int(wall_price * 0.98)
        cheap_qty = 0
        gap_qty = 0
        for price, lvl_qty in levels:
            if price <= cheap_cap:
                cheap_qty += lvl_qty
            elif wall_price > cheap_cap and price < wall_floor:
                gap_qty += lvl_qty

        return (
            min_buyout,
            entry_price,
            wall_price,
            total_qty,
            num_auctions,
            cheap_qty,
            gap_qty,
            book_p25_price,
        )

    def _compute_synthetic_tape(
        self,
        snapshot_ts: datetime,
        cur_lots: dict[int, tuple[int, int, int, str]],
        cur_entries: dict[int, int],
    ) -> tuple[dict[int, tuple[int, int]], bool]:
        """
        Синтетическая лента сделок по диффу auction_id + time_left между соседними часами.
        Возвращает (tape_map, is_newer_snapshot).
        """
        tape: dict[int, tuple[int, int]] = {}
        is_newer = self._prev_lots_ts is None or snapshot_ts > self._prev_lots_ts

        if (
            self._prev_lots
            and self._prev_lots_ts is not None
            and 0 < (snapshot_ts - self._prev_lots_ts).total_seconds() <= 5400
        ):
            sold_qty_acc: dict[int, int] = defaultdict(int)
            sold_val_acc: dict[int, int] = defaultdict(int)

            for aid, (iid, prev_p, prev_q, prev_tl) in self._prev_lots.items():
                cur = cur_lots.get(aid)
                if cur is not None:
                    cur_q = cur[2]
                    if cur_q < prev_q:
                        dq = prev_q - cur_q
                        sold_qty_acc[iid] += dq
                        sold_val_acc[iid] += dq * prev_p
                else:
                    prev_entry = self._prev_entries.get(iid, 0)
                    if (
                        prev_tl in ("LONG", "VERY_LONG", "L", "V")
                        and prev_entry > 0
                        and prev_p <= int(prev_entry * 1.25)
                    ):
                        sold_qty_acc[iid] += prev_q
                        sold_val_acc[iid] += prev_q * prev_p

            for iid, sq in sold_qty_acc.items():
                if sq > 0:
                    tape[iid] = (sq, int(sold_val_acc[iid] // sq))

        if is_newer:
            self._prev_lots = cur_lots
            self._prev_entries = cur_entries
            self._prev_lots_ts = snapshot_ts

        return tape, is_newer

    async def fetch_market_snapshot(self) -> tuple[datetime, list[MarketTick]]:
        async with httpx.AsyncClient() as client:
            token = await self._get_token(client)
            house_id = await self._discover_active_house(client, token)

            if self._commodity_mode == "regional_commodities":
                primary_url = f"{self.api_base}/data/wow/auctions/commodities"
            elif self._commodity_mode == "combined_house":
                primary_url = f"{self.api_base}/data/wow/ruleset/{self.ruleset_id}/auctions/{house_id}"
            else:
                primary_url = f"{self.api_base}/data/wow/ruleset/{self.ruleset_id}/auctions/{house_id}/commodities"

            extra_headers = {"If-Modified-Since": self._last_modified_header} if self._last_modified_header else None
            resp = await self._get_with_retry(
                client,
                primary_url,
                params={"namespace": self.namespace},
                extra_headers=extra_headers,
                timeout=45.0,
            )

            if resp.status_code == 304 and self._last_snapshot_ts is not None:
                return self._last_snapshot_ts, []

            resp.raise_for_status()

            last_mod_raw = resp.headers.get("Last-Modified")
            if last_mod_raw:
                self._last_modified_header = last_mod_raw
                snapshot_ts = parsedate_to_datetime(last_mod_raw).astimezone(timezone.utc)
            else:
                snapshot_ts = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)

            self._last_snapshot_ts = snapshot_ts
            primary_auctions = resp.json().get("auctions") or []

            if primary_auctions and not self._logged_sample_lot:
                logger.info(f"Blizzard sample lot keys: {list(primary_auctions[0].keys())} | {primary_auctions[0]}")
                self._logged_sample_lot = True

            comm_books: dict[int, list[tuple[int, int]]] = defaultdict(list)
            cur_lots: dict[int, tuple[int, int, int, str]] = {}

            for row in primary_auctions:
                item_obj = row.get("item") or {}
                iid = int(item_obj.get("id") or 0)
                qty = max(1, int(row.get("quantity") or 1))
                unit_p = int(row.get("unit_price") or 0)
                if unit_p <= 0:
                    buyout = int(row.get("buyout") or 0)
                    if buyout > 0:
                        unit_p = buyout // qty
                if iid > 0 and unit_p > 0:
                    comm_books[iid].append((unit_p, qty))
                    aid = int(row.get("id") or 0)
                    if aid > 0:
                        cur_lots[aid] = (iid, unit_p, qty, str(row.get("time_left") or ""))

            regular_auctions = []
            if self._commodity_mode != "combined_house" and house_id > 0:
                items_url = f"{self.api_base}/data/wow/ruleset/{self.ruleset_id}/auctions/{house_id}"
                items_resp = await self._get_with_retry(
                    client,
                    items_url,
                    params={"namespace": self.namespace},
                    timeout=45.0,
                )
                if items_resp.status_code == 200:
                    regular_auctions = items_resp.json().get("auctions") or []
                else:
                    logger.warning(f"Blizzard regular_auctions HTTP {items_resp.status_code}")

            await self._load_tape_state()

            async with async_session_factory() as session:
                meta_rows = (
                    await session.execute(
                        select(
                            ItemMeta.item_id,
                            ItemMeta.tsm_market_value,
                            ItemMeta.velocity_score,
                            ItemMeta.is_active_pool,
                            ItemMeta.is_hidden,
                        )
                    )
                ).all()
                known_meta: dict[int, tuple[int, float, bool, bool]] = {
                    int(iid): (int(tsm or 0), float(vel or 0.0), bool(active), bool(hidden))
                    for iid, tsm, vel, active, hidden in meta_rows
                }

                reg_books: dict[int, list[tuple[int, int]]] = defaultdict(list)
                for row in regular_auctions:
                    item_obj = row.get("item") or {}
                    iid = int(item_obj.get("id") or 0)
                    if iid <= 0:
                        continue
                    buyout = int(row.get("buyout") or 0)
                    qty = max(1, int(row.get("quantity") or 1))
                    if buyout > 0:
                        unit_p = buyout // qty
                        reg_books[iid].append((unit_p, qty))
                        aid = int(row.get("id") or 0)
                        if aid > 0:
                            cur_lots[aid] = (iid, unit_p, qty, str(row.get("time_left") or ""))

                missing_diag = [
                    iid for iid in _DIAG_WATCH_IDS
                    if iid not in comm_books and iid not in reg_books
                ]
                if missing_diag:
                    logger.warning(
                        f"Blizzard API raw missing watch IDs: {missing_diag} "
                        f"(primary={len(primary_auctions)}, regular={len(regular_auctions)}, unique_comm={len(comm_books)})"
                    )

                all_candidate_ids = set(comm_books.keys()) | set(reg_books.keys())
                parsed_books: dict[int, tuple[int, int, int, int, int, int, int, int]] = {}
                cur_entries: dict[int, int] = {}

                for iid in all_candidate_ids:
                    book = comm_books.get(iid, []) + reg_books.get(iid, [])
                    if not book:
                        continue
                    stats = self._analyze_commodity_book(book)
                    parsed_books[iid] = stats
                    cur_entries[iid] = stats[1]

                tape_map, is_newer_snap = self._compute_synthetic_tape(snapshot_ts, cur_lots, cur_entries)
                has_v4_cols = hasattr(MarketTick, "cheap_qty")

                ticks: list[MarketTick] = []
                new_meta_rows: list[dict] = []
                activate_ids: list[int] = []
                velocity_updates: list[tuple[int, float]] = []
                dow = snapshot_ts.weekday()
                hod = snapshot_ts.hour

                for iid, stats in parsed_books.items():
                    min_b, entry_p, wall_p, total_q, num_auc, cheap_q, gap_q, p25_p = stats
                    meta = known_meta.get(iid)

                    if meta is None:
                        est_velocity = round(max(1.0, min(5000.0, total_q * 0.35)), 1)
                        new_meta_rows.append(
                            {
                                "item_id": iid,
                                "name": f"Item_{iid}",
                                "category": "commodity" if iid in comm_books else "regular",
                                "max_stack": 20,
                                "vendor_sell_price": 0,
                                "tsm_market_value": 0,
                                "tsm_historical_value": 0,
                                "tsm_sale_rate": 0.0,
                                "is_active_pool": True,
                                "is_hidden": False,
                                "velocity_score": est_velocity,
                                "meta_resolved": False,
                            }
                        )
                        ref_market = 0
                    else:
                        tsm_mv, vel_score, is_active, is_hidden = meta
                        if vel_score <= 0:
                            velocity_updates.append((iid, round(max(1.0, min(5000.0, total_q * 0.35)), 1)))
                        if not is_active and not is_hidden:
                            activate_ids.append(iid)
                        ref_market = tsm_mv

                    sold_q, sold_vwap = tape_map.get(iid, (0, 0))

                    tick_kwargs = dict(
                        snapshot_ts=snapshot_ts,
                        day_of_week=dow,
                        hour_of_day=hod,
                        source="blizzard",
                        item_id=iid,
                        min_buyout=min_b,
                        entry_price=entry_p,
                        wall_price=wall_p,
                        market_value=ref_market,
                        quantity=total_q,
                        num_auctions=num_auc,
                    )
                    if has_v4_cols:
                        tick_kwargs.update(
                            cheap_qty=cheap_q,
                            gap_qty=gap_q,
                            book_p25_price=p25_p,
                            est_sold_qty=sold_q,
                            est_sold_vwap=sold_vwap,
                        )
                    ticks.append(MarketTick(**tick_kwargs))

                new_items_added = len(new_meta_rows)
                meta_changed = False
                if new_meta_rows:
                    for i in range(0, len(new_meta_rows), 500):
                        chunk = new_meta_rows[i : i + 500]
                        stmt = pg_insert(ItemMeta).values(chunk).on_conflict_do_nothing(
                            index_elements=["item_id"]
                        )
                        await session.execute(stmt)
                    meta_changed = True
                if activate_ids:
                    for i in range(0, len(activate_ids), 500):
                        await session.execute(
                            update(ItemMeta)
                            .where(ItemMeta.item_id.in_(activate_ids[i : i + 500]))
                            .values(is_active_pool=True)
                        )
                    meta_changed = True
                if velocity_updates:
                    for iid_u, vel_u in velocity_updates:
                        await session.execute(
                            update(ItemMeta)
                            .where(ItemMeta.item_id == iid_u)
                            .values(velocity_score=vel_u)
                        )
                    meta_changed = True
                if meta_changed:
                    await session.commit()

            # Ленту сделок держим только по commodities — иначе 140к лотов BoE раздуют collector_state
            tape_keep_ids = set(comm_books.keys())
            if is_newer_snap and cur_lots and tape_keep_ids:
                await self._save_tape_state(snapshot_ts, cur_lots, cur_entries, tape_keep_ids)

            try:
                fresh_token = await self._get_token(client)
                await self.resolve_unknown_items(client, fresh_token, limit=60)
            except Exception as exc:
                logger.warning("Blizzard Static API: пропуск догрузки метаданных на этом срезе: %s", exc)

        logger.info(
            f"Blizzard Forever v4 ({self._commodity_mode}, house {self.house_id}): "
            f"разобрано {len(primary_auctions)} лотов -> {len(ticks)} позиций "
            f"(новых: {new_items_added}, лента сделок: {len(tape_map)} поз.)."
        )
        return snapshot_ts, ticks