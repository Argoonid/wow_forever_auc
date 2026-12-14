with src as (
    select *
    from {{ source('wow_raw', 'signal_calls') }}
)

select
    id as call_id,
    snapshot_id,
    called_at,
    (called_at at time zone 'UTC')::date as called_date_utc,
    item_id,
    tag,
    reason,
    coalesce(nullif(btrim(model_version), ''), 'unknown') as model_version,
    status,

    buy_price_copper,
    predicted_sell_copper,
    local_median_copper,
    max_observed_copper,
    predicted_profit_copper,

    round(buy_price_copper::numeric / 10000.0, 4) as buy_price_gold,
    round(predicted_sell_copper::numeric / 10000.0, 4) as predicted_sell_gold,
    round(local_median_copper::numeric / 10000.0, 4) as local_median_gold,
    round(max_observed_copper::numeric / 10000.0, 4) as max_observed_gold,
    round(predicted_profit_copper::numeric / 10000.0, 4) as predicted_profit_gold,

    predicted_roi,
    actual_roi,
    z_score,
    recommended_qty,

    -- Распаковка JSON-метрик скоринга v4
    nullif(metrics ->> 'p_fill', '')::numeric(6, 3) as p_fill,
    nullif(metrics ->> 'ev_roi', '')::numeric(10, 2) as ev_roi,
    nullif(metrics ->> 'bounces', '')::numeric::integer as bounces,
    nullif(metrics ->> 'peak_hour_utc', '')::numeric::smallint as peak_hour_utc,
    nullif(metrics ->> 'list_hours', '')::numeric::smallint as list_hours,
    nullif(metrics ->> 'cheap_qty', '')::numeric::integer as call_cheap_qty,
    nullif(metrics ->> 'gap_qty', '')::numeric::integer as call_gap_qty,
    nullif(metrics ->> 'avg_sold_hr', '')::numeric(10, 2) as call_avg_sold_hr,

    resolved_at,
    case
        when resolved_at is not null
        then round(extract(epoch from (resolved_at - called_at))::numeric / 3600.0, 2)
    end as hours_to_resolve
from src
where snapshot_id >= {{ var("min_snapshot_id") }}