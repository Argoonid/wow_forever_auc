{{ config(
    materialized='incremental',
    unique_key='daily_item_key',
    incremental_strategy='delete+insert',
    on_schema_change='append_new_columns',
    indexes=[
        {'columns': ['daily_item_key'], 'unique': True},
        {'columns': ['snapshot_date_utc']},
        {'columns': ['item_id', 'snapshot_date_utc']},
    ]
) }}

with ticks as (
    select
        t.snapshot_date_utc,
        t.snapshot_ts,
        t.hour_of_day,
        t.item_id,
        i.item_name,
        i.category,
        t.entry_price_gold,
        t.wall_spread_pct,
        t.quantity,
        t.num_auctions,
        t.cheap_qty,
        t.gap_qty,
        t.est_sold_qty,
        t.est_sold_vwap_copper,
        t.est_sold_turnover_gold
    from {{ ref('stg_market_ticks') }} as t
    inner join {{ ref('stg_items_meta') }} as i
        on t.item_id = i.item_id
    {% if is_incremental() %}
    -- Пересчитываем только последние 2 UTC-суток с опорой на индекс ix_market_ticks_snapshot_ts
    where t.snapshot_ts >= (
        (
            select coalesce(max(snapshot_date_utc) - 1, date '2020-01-01')
            from {{ this }}
        )::timestamp at time zone 'UTC'
    )
    {% endif %}
)

select
    (snapshot_date_utc::text || '-' || item_id::text) as daily_item_key,
    snapshot_date_utc,
    item_id,
    max(item_name) as item_name,
    max(category) as category,

    count(*)::smallint as ticks_count,
    count(distinct hour_of_day)::smallint as active_hours_count,

    -- Распределение цен дня (золото)
    min(entry_price_gold) as min_entry_gold,
    round((percentile_cont(0.10) within group (order by entry_price_gold))::numeric, 4) as p10_entry_gold,
    round((percentile_cont(0.50) within group (order by entry_price_gold))::numeric, 4) as median_entry_gold,
    round(avg(entry_price_gold)::numeric, 4) as avg_entry_gold,
    round((percentile_cont(0.90) within group (order by entry_price_gold))::numeric, 4) as p90_entry_gold,
    max(entry_price_gold) as max_entry_gold,

    -- Волатильность внутри дня
    round(coalesce(stddev_samp(entry_price_gold), 0)::numeric, 4) as entry_stddev_gold,
    case
        when count(*) >= 2 and avg(entry_price_gold) > 0
        then round((coalesce(stddev_samp(entry_price_gold), 0)::numeric / avg(entry_price_gold)::numeric) * 100.0, 2)
    end as intraday_cv_pct,
    case
        when min(entry_price_gold) > 0
        then round(((max(entry_price_gold) - min(entry_price_gold))::numeric / min(entry_price_gold)::numeric) * 100.0, 2)
    end as intraday_range_pct,

    -- Стакан и спреды
    round(avg(wall_spread_pct)::numeric, 2) as avg_wall_spread_pct,
    round(avg(quantity)::numeric, 1) as avg_quantity,
    max(quantity)::integer as max_quantity,
    round(avg(num_auctions)::numeric, 1) as avg_num_auctions,
    round(avg(cheap_qty)::numeric, 1) as avg_cheap_qty,
    round(avg(gap_qty)::numeric, 1) as avg_gap_qty,

    -- Синтетическая лента сделок
    coalesce(sum(est_sold_qty), 0)::bigint as total_est_sold_qty,
    round(coalesce(sum(est_sold_turnover_gold), 0)::numeric, 2) as total_est_turnover_gold,
    count(*) filter (where est_sold_qty > 0)::smallint as tape_active_ticks,
    case
        when sum(est_sold_qty) > 0
        then round(
            (sum(est_sold_qty::numeric * est_sold_vwap_copper::numeric) / sum(est_sold_qty)::numeric) / 10000.0,
            4
        )
    end as vwap_sold_gold,

    now() as updated_at
from ticks
group by snapshot_date_utc, item_id