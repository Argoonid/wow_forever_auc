with src as (
    select *
    from {{ source('wow_raw', 'market_ticks') }}
)

select
    (snapshot_id::text || '-' || item_id::text) as tick_key,
    id as raw_tick_id,
    snapshot_id,
    snapshot_ts,
    (snapshot_ts at time zone 'UTC')::date as snapshot_date_utc,
    day_of_week,
    hour_of_day,
    source,
    item_id,

    -- Исходные цены в меди (без потери точности)
    min_buyout as min_buyout_copper,
    entry_price as entry_price_copper,
    wall_price as wall_price_copper,
    coalesce(book_p25_price, 0) as book_p25_price_copper,
    coalesce(est_sold_vwap, 0) as est_sold_vwap_copper,

    -- Нормализованные цены в золоте (1g = 10 000c)
    round(min_buyout::numeric / 10000.0, 4) as min_buyout_gold,
    round(entry_price::numeric / 10000.0, 4) as entry_price_gold,
    case
        when wall_price is not null and wall_price > 0
        then round(wall_price::numeric / 10000.0, 4)
    end as wall_price_gold,
    round(coalesce(book_p25_price, 0)::numeric / 10000.0, 4) as book_p25_price_gold,
    case
        when coalesce(est_sold_vwap, 0) > 0
        then round(est_sold_vwap::numeric / 10000.0, 4)
    end as est_sold_vwap_gold,

    -- Глубина стакана и синтетическая лента сделок
    coalesce(quantity, 0) as quantity,
    coalesce(num_auctions, 0) as num_auctions,
    coalesce(cheap_qty, 0) as cheap_qty,
    coalesce(gap_qty, 0) as gap_qty,
    coalesce(est_sold_qty, 0) as est_sold_qty,

    -- Базовые расчётные метрики тика
    case
        when wall_price is not null and wall_price > entry_price and entry_price > 0
        then round(((wall_price - entry_price)::numeric / entry_price::numeric) * 100.0, 2)
    end as wall_spread_pct,
    round(
        (coalesce(est_sold_qty, 0)::numeric * coalesce(est_sold_vwap, 0)::numeric) / 10000.0,
        4
    ) as est_sold_turnover_gold
from src
where source = '{{ var("active_source") }}'
  and snapshot_id >= {{ var("min_snapshot_id") }}
  and entry_price > 0