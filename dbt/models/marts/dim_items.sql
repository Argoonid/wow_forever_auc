{{ config(
    materialized='table',
    indexes=[
        {'columns': ['item_id'], 'unique': True},
        {'columns': ['category']},
        {'columns': ['liquidity_tier']},
    ]
) }}

with items as (
    select *
    from {{ ref('stg_items_meta') }}
),

latest_snap as (
    select max(snapshot_id) as max_snapshot_id
    from {{ ref('stg_market_ticks') }}
),

hot_agg as (
    select
        item_id,
        min(snapshot_ts) as first_seen_hot_ts,
        max(snapshot_ts) as last_seen_hot_ts,
        count(*)::integer as hot_ticks_count,
        round(avg(quantity)::numeric, 1) as avg_quantity_hot,
        round(avg(num_auctions)::numeric, 1) as avg_num_auctions_hot,
        coalesce(sum(est_sold_qty), 0)::bigint as total_est_sold_qty_hot,
        round(coalesce(sum(est_sold_turnover_gold), 0)::numeric, 2) as total_est_turnover_gold_hot
    from {{ ref('stg_market_ticks') }}
    group by item_id
),

latest_tick as (
    select distinct on (item_id)
        item_id,
        snapshot_id as latest_snapshot_id,
        entry_price_gold as latest_entry_price_gold,
        quantity as latest_quantity,
        num_auctions as latest_num_auctions
    from {{ ref('stg_market_ticks') }}
    order by item_id, snapshot_id desc
)

select
    i.item_id,
    i.item_name,
    i.category,
    i.max_stack,
    i.vendor_sell_price_copper,
    i.vendor_sell_price_gold,
    i.tsm_market_value_gold,
    i.tsm_sale_rate,
    i.is_active_pool,
    i.velocity_score,
    i.meta_resolved,
    i.icon_name,

    h.first_seen_hot_ts,
    h.last_seen_hot_ts,
    coalesce(h.hot_ticks_count, 0) as hot_ticks_count,
    coalesce(h.avg_quantity_hot, 0) as avg_quantity_hot,
    coalesce(h.avg_num_auctions_hot, 0) as avg_num_auctions_hot,
    coalesce(h.total_est_sold_qty_hot, 0) as total_est_sold_qty_hot,
    coalesce(h.total_est_turnover_gold_hot, 0) as total_est_turnover_gold_hot,

    lt.latest_snapshot_id,
    lt.latest_entry_price_gold,
    coalesce(lt.latest_quantity, 0) as latest_quantity,
    coalesce(lt.latest_num_auctions, 0) as latest_num_auctions,
    coalesce(lt.latest_snapshot_id = ls.max_snapshot_id, false) as is_in_latest_snapshot,

    case
        when coalesce(h.avg_num_auctions_hot, 0) >= 20 and coalesce(h.avg_quantity_hot, 0) >= 100 then 'high'
        when coalesce(h.avg_num_auctions_hot, 0) >= 6 and coalesce(h.avg_quantity_hot, 0) >= 15 then 'medium'
        when coalesce(h.hot_ticks_count, 0) > 0 then 'low'
        else 'dormant'
    end as liquidity_tier,

    i.updated_at as meta_updated_at
from items as i
left join hot_agg as h
    on i.item_id = h.item_id
left join latest_tick as lt
    on i.item_id = lt.item_id
cross join latest_snap as ls