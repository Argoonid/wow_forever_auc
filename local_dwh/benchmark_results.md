# PostgreSQL 16 Local DWH Benchmarks — Было / Стало

- **Снято (UTC):** `2026-12-18 11:50:43 UTC`
- **СУБД:** `PostgreSQL 16.15 on x86_64-pc-linux-musl` (Docker, порт `5434`)
- **Объём схемы `bench`:** `4,041,352` строк, `31` партиций (30 недельных + default)
- **Конфиг памяти:** `shared_buffers=65536 8kB`, `work_mem=32768 kB`, `effective_cache_size=196608 8kB`, `random_page_cost=1.1`
- **Опорный предмет:** `Арканитовый слиток` (`item_id=12360`)

## Сводная таблица результатов

| Кейс | План (БЫЛО → СТАЛО) | БЫЛО (ms) | СТАЛО (ms) | Ускорение | Буферы БЫЛО (shared / temp) | Буферы СТАЛО (shared / temp) | Строк |
| :--- | :--- | ---: | ---: | :---: | :--- | :--- | ---: |
| Partition Pruning + составной индекс (7 дней по одному item_id) | `Parallel Seq Scan + Sort: quicksort  Memory: 28kB` → `Partition Pruning (2/31 parts) + Index Scan` | 207.34 | 0.19 | **1068.8x** | `hit=242 / read=73,328` | `hit=165 / read=7` | 165 |
| Антипаттерн ::date vs SARGable полуинтервал (1 сутки на opt) | `All Partitions (31/31 parts) + Parallel Seq Scan` → `Partition Pruning (1/31 parts) + Index Scan` | 376.55 | 3.87 | **97.4x** | `hit=14,957 / read=58,509` | `hit=474 / read=0` | 1 |
| Тяжёлая 14-дневная агрегация (медианы + оборот) vs Materialized View | `Parallel Seq Scan + Sort: quicksort  Memory: 14960kB` → `Index Scan` | 455.33 | 3.12 | **145.8x** | `hit=258 / read=73,456` | `hit=1,937 / read=294` | 15,537 |
| Оконная функция (Топ-5 по категориям/дням) + work_mem / Sort | `Seq Scan + Sort: external merge  Disk: 15256kB` → `Seq Scan + Sort: quicksort  Memory: 1481kB` | 286.29 | 260.32 | **1.10x** | `hit=278 / read=3,192 (temp r=1,907 / w=1,912)` | `hit=3,470 / read=0` | 11,004 |

## Полные планы `EXPLAIN (ANALYZE, BUFFERS)`

### Кейс 1. Partition Pruning + составной индекс (7 дней по одному item_id)

Выборка тиков `Арканитовый слиток` (`item_id=12360`) за окно `[2026-12-04 .. 2026-12-11)`.

#### БЫЛО (bench.market_ticks_raw) — `207.34 ms` (`hit=242 / read=73,328`)

```sql
SELECT snapshot_ts, entry_price, wall_price, quantity, num_auctions, est_sold_qty
FROM bench.market_ticks_raw
WHERE item_id = 12360
  AND snapshot_ts >= '2026-12-04 00:00:00+00'::timestamptz
  AND snapshot_ts < '2026-12-11 00:00:00+00'::timestamptz
ORDER BY snapshot_ts;
```

```text
Gather Merge  (cost=103925.86..103938.46 rows=108 width=36) (actual time=181.592..186.057 rows=165 loops=1)
  Workers Planned: 2
  Workers Launched: 2
  Buffers: shared hit=242 read=73328
  ->  Sort  (cost=102925.84..102925.98 rows=54 width=36) (actual time=169.621..169.624 rows=55 loops=3)
        Sort Key: snapshot_ts
        Sort Method: quicksort  Memory: 28kB
        Buffers: shared hit=242 read=73328
        Worker 0:  Sort Method: quicksort  Memory: 28kB
        Worker 1:  Sort Method: quicksort  Memory: 28kB
        ->  Parallel Seq Scan on market_ticks_raw  (cost=0.00..102924.29 rows=54 width=36) (actual time=97.076..169.172 rows=55 loops=3)
              Filter: ((snapshot_ts >= '2026-12-04 00:00:00+00'::timestamp with time zone) AND (snapshot_ts < '2026-12-11 00:00:00+00'::timestamp with time zone) AND (item_id = 12360))
              Rows Removed by Filter: 1347062
              Buffers: shared hit=128 read=73328
Planning:
  Buffers: shared hit=23
Planning Time: 0.165 ms
JIT:
  Functions: 12
  Options: Inlining false, Optimization false, Expressions true, Deforming true
  Timing: Generation 1.646 ms, Inlining 0.000 ms, Optimization 1.142 ms, Emission 15.553 ms, Total 18.342 ms
Execution Time: 207.342 ms
```

#### СТАЛО (bench.market_ticks_opt) — `0.19 ms` (`hit=165 / read=7`)

```sql
SELECT snapshot_ts, entry_price, wall_price, quantity, num_auctions, est_sold_qty
FROM bench.market_ticks_opt
WHERE item_id = 12360
  AND snapshot_ts >= '2026-12-04 00:00:00+00'::timestamptz
  AND snapshot_ts < '2026-12-11 00:00:00+00'::timestamptz
ORDER BY snapshot_ts;
```

```text
Append  (cost=0.84..167.67 rows=147 width=36) (actual time=0.023..0.163 rows=165 loops=1)
  Buffers: shared hit=165 read=7
  ->  Index Scan using market_ticks_opt_p_2026_11_30_item_id_snapshot_ts_idx on market_ticks_opt_p_2026_11_30 market_ticks_opt_1  (cost=0.42..73.36 rows=64 width=36) (actual time=0.023..0.077 rows=72 loops=1)
        Index Cond: ((item_id = 12360) AND (snapshot_ts >= '2026-12-04 00:00:00+00'::timestamp with time zone) AND (snapshot_ts < '2026-12-11 00:00:00+00'::timestamp with time zone))
        Buffers: shared hit=72 read=3
  ->  Index Scan using market_ticks_opt_p_2026_12_07_item_id_snapshot_ts_idx on market_ticks_opt_p_2026_12_07 market_ticks_opt_2  (cost=0.42..93.58 rows=83 width=36) (actual time=0.013..0.077 rows=93 loops=1)
        Index Cond: ((item_id = 12360) AND (snapshot_ts >= '2026-12-04 00:00:00+00'::timestamp with time zone) AND (snapshot_ts < '2026-12-11 00:00:00+00'::timestamp with time zone))
        Buffers: shared hit=93 read=4
Planning:
  Buffers: shared hit=47
Planning Time: 0.391 ms
Execution Time: 0.194 ms
```

### Кейс 2. Антипаттерн ::date vs SARGable полуинтервал (1 сутки на opt)

Агрегация одного дня `2026-12-08` на партиционированной таблице `bench.market_ticks_opt`.

#### БЫЛО (WHERE snapshot_ts::date = ...) — `376.55 ms` (`hit=14,957 / read=58,509`)

```sql
SELECT COUNT(*) AS ticks, AVG(entry_price)::bigint AS avg_entry, SUM(est_sold_qty) AS sold_qty
FROM bench.market_ticks_opt
WHERE snapshot_ts::date = '2026-12-08';
```

```text
Finalize Aggregate  (cost=103972.38..103972.39 rows=1 width=24) (actual time=363.053..369.692 rows=1 loops=1)
  Buffers: shared hit=14957 read=58509 written=13912
  ->  Gather  (cost=103972.15..103972.36 rows=2 width=48) (actual time=362.673..369.662 rows=3 loops=1)
        Workers Planned: 2
        Workers Launched: 2
        Buffers: shared hit=14957 read=58509 written=13912
        ->  Partial Aggregate  (cost=102972.15..102972.16 rows=1 width=48) (actual time=337.202..337.208 rows=1 loops=3)
              Buffers: shared hit=14957 read=58509 written=13912
              ->  Parallel Append  (cost=0.00..102909.02 rows=8416 width=12) (actual time=263.151..336.770 rows=8259 loops=3)
                    Buffers: shared hit=14957 read=58509 written=13912
                    ->  Seq Scan on market_ticks_opt_p_2026_12_14 market_ticks_opt_30  (cost=0.00..0.00 rows=1 width=12) (actual time=0.021..0.021 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                    ->  Seq Scan on market_ticks_opt_default market_ticks_opt_31  (cost=0.00..0.00 rows=1 width=12) (actual time=0.019..0.019 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_06_08 market_ticks_opt_3  (cost=0.00..4260.89 rows=363 width=12) (actual time=80.286..80.286 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 174382
                          Buffers: shared read=3171 written=8
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_07_06 market_ticks_opt_7  (cost=0.00..4260.89 rows=363 width=12) (actual time=90.658..90.658 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 174382
                          Buffers: shared hit=9 read=3162 written=7
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_08_03 market_ticks_opt_11  (cost=0.00..4260.89 rows=363 width=12) (actual time=41.037..41.037 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 174382
                          Buffers: shared hit=9 read=3162
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_08_31 market_ticks_opt_15  (cost=0.00..4260.89 rows=363 width=12) (actual time=37.917..37.917 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 174382
                          Buffers: shared hit=2 read=3169
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_09_28 market_ticks_opt_19  (cost=0.00..4260.89 rows=363 width=12) (actual time=79.028..79.028 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 174382
                          Buffers: shared read=3171 written=1768
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_10_26 market_ticks_opt_23  (cost=0.00..4260.89 rows=363 width=12) (actual time=12.355..12.355 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 174382
                          Buffers: shared hit=3171
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_11_23 market_ticks_opt_27  (cost=0.00..4260.89 rows=363 width=12) (actual time=67.990..67.990 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 174382
                          Buffers: shared hit=1364 read=1807 written=1683
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_06_15 market_ticks_opt_4  (cost=0.00..4227.27 rows=360 width=12) (actual time=55.473..55.473 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 173003
                          Buffers: shared read=3146 written=1819
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_07_13 market_ticks_opt_8  (cost=0.00..4227.27 rows=360 width=12) (actual time=64.140..64.140 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 173003
                          Buffers: shared read=3146 written=1947
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_08_10 market_ticks_opt_12  (cost=0.00..4227.27 rows=360 width=12) (actual time=38.186..38.186 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 173003
                          Buffers: shared read=3146 written=1260
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_09_07 market_ticks_opt_16  (cost=0.00..4227.27 rows=360 width=12) (actual time=34.666..34.666 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 173003
                          Buffers: shared read=3146 written=242
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_10_05 market_ticks_opt_20  (cost=0.00..4227.27 rows=360 width=12) (actual time=27.420..27.420 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 173003
                          Buffers: shared read=3146
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_11_02 market_ticks_opt_24  (cost=0.00..4227.27 rows=360 width=12) (actual time=9.355..9.355 rows=0 loops=3)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 57668
                          Buffers: shared read=3146 written=3
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_11_30 market_ticks_opt_28  (cost=0.00..4227.27 rows=360 width=12) (actual time=30.734..30.734 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 173003
                          Buffers: shared hit=73 read=3073
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_06_22 market_ticks_opt_5  (cost=0.00..3296.30 rows=359 width=12) (actual time=22.229..22.229 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 122094
                          Buffers: shared read=2219 written=843
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_07_20 market_ticks_opt_9  (cost=0.00..3296.30 rows=359 width=12) (actual time=28.740..28.741 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 122094
                          Buffers: shared read=2219 written=832
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_08_17 market_ticks_opt_13  (cost=0.00..3296.30 rows=359 width=12) (actual time=54.329..54.330 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 122094
                          Buffers: shared read=2219 written=2025
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_09_14 market_ticks_opt_17  (cost=0.00..3296.30 rows=359 width=12) (actual time=46.228..46.228 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 122094
                          Buffers: shared hit=28 read=2191 written=1463
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_10_12 market_ticks_opt_21  (cost=0.00..3296.30 rows=359 width=12) (actual time=11.549..11.549 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 122094
                          Buffers: shared hit=85 read=2134
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_11_09 market_ticks_opt_25  (cost=0.00..3296.30 rows=359 width=12) (actual time=9.652..9.652 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 122094
                          Buffers: shared hit=1993 read=226
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_12_07 market_ticks_opt_29  (cost=0.00..3264.26 rows=355 width=12) (actual time=1.455..9.585 rows=24776 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 96067
                          Buffers: shared hit=2198
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_06_01 market_ticks_opt_2  (cost=0.00..2910.68 rows=317 width=12) (actual time=9.285..9.285 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 107857
                          Buffers: shared read=1959
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_06_29 market_ticks_opt_6  (cost=0.00..2910.68 rows=317 width=12) (actual time=12.080..12.080 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 107857
                          Buffers: shared read=1959
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_07_27 market_ticks_opt_10  (cost=0.00..2910.68 rows=317 width=12) (actual time=10.276..10.276 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 107857
                          Buffers: shared hit=10 read=1949 written=12
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_08_24 market_ticks_opt_14  (cost=0.00..2910.68 rows=317 width=12) (actual time=9.858..9.858 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 107857
                          Buffers: shared hit=138 read=1821
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_09_21 market_ticks_opt_18  (cost=0.00..2910.68 rows=317 width=12) (actual time=6.336..6.336 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 107857
                          Buffers: shared hit=1959
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_10_19 market_ticks_opt_22  (cost=0.00..2910.68 rows=317 width=12) (actual time=6.472..6.472 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 107857
                          Buffers: shared hit=1959
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_11_16 market_ticks_opt_26  (cost=0.00..2910.68 rows=317 width=12) (actual time=6.660..6.660 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 107857
                          Buffers: shared hit=1959
                    ->  Parallel Seq Scan on market_ticks_opt_p_2026_05_25 market_ticks_opt_1  (cost=0.00..33.04 rows=4 width=12) (actual time=77.503..77.503 rows=0 loops=1)
                          Filter: ((snapshot_ts)::date = '2026-12-08'::date)
                          Rows Removed by Filter: 1251
                          Buffers: shared read=22
Planning:
  Buffers: shared hit=191
Planning Time: 1.910 ms
JIT:
  Functions: 380
  Options: Inlining false, Optimization false, Expressions true, Deforming true
  Timing: Generation 32.970 ms, Inlining 0.000 ms, Optimization 11.581 ms, Emission 183.211 ms, Total 227.762 ms
Execution Time: 376.551 ms
```

#### СТАЛО (WHERE snapshot_ts >= ... AND < ...) — `3.87 ms` (`hit=474 / read=0`)

```sql
SELECT COUNT(*) AS ticks, AVG(entry_price)::bigint AS avg_entry, SUM(est_sold_qty) AS sold_qty
FROM bench.market_ticks_opt
WHERE snapshot_ts >= '2026-12-08 00:00:00+00'::timestamptz
  AND snapshot_ts < '2026-12-09 00:00:00+00'::timestamptz;
```

```text
Aggregate  (cost=1174.77..1174.78 rows=1 width=24) (actual time=3.836..3.837 rows=1 loops=1)
  Buffers: shared hit=474
  ->  Index Scan using market_ticks_opt_p_2026_12_07_snapshot_ts_idx on market_ticks_opt_p_2026_12_07 market_ticks_opt  (cost=0.29..986.29 rows=25130 width=12) (actual time=0.057..2.836 rows=24776 loops=1)
        Index Cond: ((snapshot_ts >= '2026-12-08 00:00:00+00'::timestamp with time zone) AND (snapshot_ts < '2026-12-09 00:00:00+00'::timestamp with time zone))
        Buffers: shared hit=474
Planning Time: 0.131 ms
Execution Time: 3.867 ms
```

### Кейс 3. Тяжёлая 14-дневная агрегация (медианы + оборот) vs Materialized View

Расчёт дневных медиан (`PERCENTILE_CONT`) и оборота за 14 дней `[2026-11-27 .. 2026-12-11)`.

#### БЫЛО (сырая bench.market_ticks_raw) — `455.33 ms` (`hit=258 / read=73,456`)

```sql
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
  AND t.snapshot_ts >= '2026-11-27 00:00:00+00'::timestamptz
  AND t.snapshot_ts < '2026-12-11 00:00:00+00'::timestamptz
GROUP BY 1, 2, 3, 4;
```

```text
GroupAggregate  (cost=118410.89..182470.89 rows=343547 width=140) (actual time=209.699..452.911 rows=15537 loops=1)
  Group Key: (((t.snapshot_ts AT TIME ZONE 'UTC'::text))::date), t.item_id, (COALESCE(m.name, (('Item_'::text || (t.item_id)::text))::character varying)), (COALESCE(m.category, 'unknown'::character varying))
  Buffers: shared hit=258 read=73456
  ->  Gather Merge  (cost=118410.89..158422.60 rows=343547 width=92) (actual time=209.619..304.278 rows=344176 loops=1)
        Workers Planned: 2
        Workers Launched: 2
        Buffers: shared hit=258 read=73456
        ->  Sort  (cost=117410.87..117768.73 rows=143145 width=92) (actual time=195.498..202.500 rows=114725 loops=3)
              Sort Key: (((t.snapshot_ts AT TIME ZONE 'UTC'::text))::date), t.item_id, (COALESCE(m.name, (('Item_'::text || (t.item_id)::text))::character varying)), (COALESCE(m.category, 'unknown'::character varying))
              Sort Method: quicksort  Memory: 14960kB
              Buffers: shared hit=258 read=73456
              Worker 0:  Sort Method: quicksort  Memory: 14598kB
              Worker 1:  Sort Method: quicksort  Memory: 16247kB
              ->  Hash Left Join  (cost=62.02..105152.56 rows=143145 width=92) (actual time=44.899..143.951 rows=114725 loops=3)
                    Hash Cond: (t.item_id = m.item_id)
                    Buffers: shared hit=154 read=73456
                    ->  Parallel Seq Scan on market_ticks_raw t  (cost=0.00..102924.29 rows=143145 width=32) (actual time=44.255..113.204 rows=114725 loops=3)
                          Filter: ((entry_price > 0) AND (snapshot_ts >= '2026-11-27 00:00:00+00'::timestamp with time zone) AND (snapshot_ts < '2026-12-11 00:00:00+00'::timestamp with time zone))
                          Rows Removed by Filter: 1232392
                          Buffers: shared read=73456
                    ->  Hash  (cost=45.34..45.34 rows=1334 width=52) (actual time=0.478..0.479 rows=1334 loops=3)
                          Buckets: 2048  Batches: 1  Memory Usage: 129kB
                          Buffers: shared hit=96
                          ->  Seq Scan on items_meta m  (cost=0.00..45.34 rows=1334 width=52) (actual time=0.038..0.171 rows=1334 loops=3)
                                Buffers: shared hit=96
Planning:
  Buffers: shared hit=25 read=2
Planning Time: 0.368 ms
JIT:
  Functions: 43
  Options: Inlining false, Optimization false, Expressions true, Deforming true
  Timing: Generation 3.658 ms, Inlining 0.000 ms, Optimization 1.253 ms, Emission 29.008 ms, Total 33.919 ms
Execution Time: 455.330 ms
```

#### СТАЛО (bench.mv_daily_item_stats) — `3.12 ms` (`hit=1,937 / read=294`)

```sql
SELECT
    snapshot_date_utc,
    item_id,
    item_name,
    category,
    ticks_count,
    median_entry_gold,
    total_est_turnover_gold
FROM bench.mv_daily_item_stats
WHERE snapshot_date_utc >= '2026-11-27'::date
  AND snapshot_date_utc < '2026-12-11'::date;
```

```text
Index Scan using idx_bench_mv_daily_date_cat on mv_daily_item_stats  (cost=0.42..2160.00 rows=15751 width=70) (actual time=0.023..2.608 rows=15537 loops=1)
  Index Cond: ((snapshot_date_utc >= '2026-11-27'::date) AND (snapshot_date_utc < '2026-12-11'::date))
  Buffers: shared hit=1937 read=294
Planning:
  Buffers: shared hit=29 read=5
Planning Time: 0.311 ms
Execution Time: 3.123 ms
```

### Кейс 4. Оконная функция (Топ-5 по категориям/дням) + work_mem / Sort

Ранжирование `DENSE_RANK()` поверх всех 194,957 дневных строк `bench.mv_daily_item_stats`: дефолтный `work_mem=4MB` (spill на диск) vs `work_mem=64MB` (сортировка в RAM).

#### БЫЛО (work_mem = 4MB, default) — `286.29 ms` (`hit=278 / read=3,192 (temp r=1,907 / w=1,912)`)

```sql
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
```

```text
Sort  (cost=56262.51..56749.90 rows=194957 width=74) (actual time=284.645..284.978 rows=11004 loops=1)
  Sort Key: ranked.snapshot_date_utc DESC, ranked.category, ranked.rnk
  Sort Method: quicksort  Memory: 1481kB
  Buffers: shared hit=278 read=3192, temp read=1907 written=1912
  ->  Subquery Scan on ranked  (cost=27233.52..34057.01 rows=194957 width=74) (actual time=237.580..278.975 rows=11004 loops=1)
        Buffers: shared hit=278 read=3192, temp read=1907 written=1912
        ->  WindowAgg  (cost=27233.52..32107.44 rows=194957 width=74) (actual time=237.579..278.278 rows=11004 loops=1)
              Run Condition: (dense_rank() OVER (?) <= 5)
              Buffers: shared hit=278 read=3192, temp read=1907 written=1912
              ->  Sort  (cost=27233.52..27720.91 rows=194957 width=66) (actual time=237.571..262.836 rows=194957 loops=1)
                    Sort Key: mv_daily_item_stats.category, mv_daily_item_stats.snapshot_date_utc, mv_daily_item_stats.total_est_turnover_gold DESC, mv_daily_item_stats.item_id
                    Sort Method: external merge  Disk: 15256kB
                    Buffers: shared hit=278 read=3192, temp read=1907 written=1912
                    ->  Seq Scan on mv_daily_item_stats  (cost=0.00..5419.57 rows=194957 width=66) (actual time=0.008..22.426 rows=194957 loops=1)
                          Buffers: shared hit=278 read=3192
Planning:
  Buffers: shared hit=9
Planning Time: 0.112 ms
Execution Time: 286.294 ms
```

#### СТАЛО (work_mem = 64MB, tuned) — `260.32 ms` (`hit=3,470 / read=0`)

```sql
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
```

```text
Sort  (cost=46502.46..46989.85 rows=194957 width=74) (actual time=259.124..259.466 rows=11004 loops=1)
  Sort Key: ranked.snapshot_date_utc DESC, ranked.category, ranked.rnk
  Sort Method: quicksort  Memory: 1481kB
  Buffers: shared hit=3470
  ->  Subquery Scan on ranked  (cost=22549.27..29372.76 rows=194957 width=74) (actual time=219.801..253.196 rows=11004 loops=1)
        Buffers: shared hit=3470
        ->  WindowAgg  (cost=22549.27..27423.19 rows=194957 width=74) (actual time=219.800..252.448 rows=11004 loops=1)
              Run Condition: (dense_rank() OVER (?) <= 5)
              Buffers: shared hit=3470
              ->  Sort  (cost=22549.27..23036.66 rows=194957 width=66) (actual time=219.770..235.575 rows=194957 loops=1)
                    Sort Key: mv_daily_item_stats.category, mv_daily_item_stats.snapshot_date_utc, mv_daily_item_stats.total_est_turnover_gold DESC, mv_daily_item_stats.item_id
                    Sort Method: quicksort  Memory: 24664kB
                    Buffers: shared hit=3470
                    ->  Seq Scan on mv_daily_item_stats  (cost=0.00..5419.57 rows=194957 width=66) (actual time=0.011..16.245 rows=194957 loops=1)
                          Buffers: shared hit=3470
Planning Time: 0.217 ms
Execution Time: 260.324 ms
```
