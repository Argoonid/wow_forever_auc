{{ config(materialized='view') }}

with ticks as (
    select *
    from {{ ref('stg_market_ticks') }}
),

items as (
    select
        item_id,
        item_name,
        category,
        vendor_sell_price_copper,
        vendor_sell_price_gold
    from {{ ref('stg_items_meta') }}
),

runs as (
    select
        snapshot_id,
        gap_minutes,
        is_continuous
    from {{ ref('stg_snapshot_runs') }}
)

select
    t.tick_key,
    t.snapshot_id,
    t.snapshot_ts,
    t.snapshot_date_utc,
    t.day_of_week,
    t.hour_of_day,
    r.gap_minutes,
    coalesce(r.is_continuous, true) as is_continuous,

    t.item_id,
    i.item_name,
    i.category,

    t.min_buyout_gold,
    t.entry_price_gold,
    t.wall_price_gold,
    t.book_p25_price_gold,
    t.est_sold_vwap_gold,
    i.vendor_sell_price_gold,

    t.quantity,
    t.num_auctions,
    t.cheap_qty,
    t.gap_qty,
    t.est_sold_qty,

    t.wall_spread_pct,
    t.est_sold_turnover_gold,
    (t.wall_price_copper is not null and t.wall_price_copper > t.entry_price_copper) as has_wall,
    (t.est_sold_qty > 0) as has_tape_sales,
    case
        when i.vendor_sell_price_copper > 0
        then round(t.entry_price_copper::numeric / i.vendor_sell_price_copper::numeric, 2)
    end as vendor_floor_ratio
from ticks as t
inner join items as i
    on t.item_id = i.item_id
left join runs as r
    on t.snapshot_id = r.snapshot_id