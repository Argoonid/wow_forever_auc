{{ config(
    materialized='table',
    indexes=[
        {'columns': ['call_id'], 'unique': True},
        {'columns': ['called_date_utc']},
        {'columns': ['status']},
        {'columns': ['item_id']},
    ]
) }}

with calls as (
    select *
    from {{ ref('stg_signal_calls') }}
),

items as (
    select
        item_id,
        item_name,
        category
    from {{ ref('stg_items_meta') }}
)

select
    c.call_id,
    c.snapshot_id,
    c.called_at,
    c.called_date_utc,
    c.item_id,
    coalesce(i.item_name, 'Item_' || c.item_id::text) as item_name,
    coalesce(i.category, 'hidden_or_unknown') as category,
    (i.item_id is not null) as is_item_visible,

    c.tag,
    c.model_version,
    c.status,
    (c.status <> 'pending') as is_resolved,
    (c.status in ('hit', 'partial')) as is_win,

    c.buy_price_gold,
    c.predicted_sell_gold,
    c.local_median_gold,
    c.max_observed_gold,
    c.predicted_profit_gold,

    c.predicted_roi,
    c.actual_roi,
    case
        when c.status <> 'pending'
        then round((c.actual_roi - c.predicted_roi)::numeric, 2)
    end as roi_error,
    c.z_score,
    c.recommended_qty,

    c.p_fill,
    c.ev_roi,
    c.bounces,
    c.peak_hour_utc,
    c.list_hours,
    c.call_cheap_qty,
    c.call_gap_qty,
    c.call_avg_sold_hr,

    c.resolved_at,
    c.hours_to_resolve,
    c.reason
from calls as c
left join items as i
    on c.item_id = i.item_id