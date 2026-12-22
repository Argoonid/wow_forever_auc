{{ config(
    materialized='table',
    indexes=[
        {'columns': ['daily_item_key'], 'unique': True},
        {'columns': ['snapshot_date_utc']},
        {'columns': ['is_anomaly']},
        {'columns': ['item_id', 'snapshot_date_utc']},
    ]
) }}

with date_bounds as (
    select max(snapshot_date_utc) as max_date
    from {{ ref('mart_daily_item_liquidity') }}
),

buffered_daily as (
    select
        m.daily_item_key,
        m.snapshot_date_utc,
        m.item_id,
        d.item_name,
        d.category,
        d.liquidity_tier,
        m.ticks_count,
        m.median_entry_gold,
        m.total_est_sold_qty,
        m.total_est_turnover_gold,
        b.max_date
    from {{ ref('mart_daily_item_liquidity') }} as m
    inner join {{ ref('dim_items') }} as d
        on m.item_id = d.item_id
    cross join date_bounds as b
    where m.snapshot_date_utc >= (b.max_date - 39)
),

rolling_stats as (
    select
        daily_item_key,
        snapshot_date_utc,
        item_id,
        item_name,
        category,
        liquidity_tier,
        ticks_count,
        median_entry_gold,
        total_est_sold_qty,
        total_est_turnover_gold,
        max_date,
        count(median_entry_gold) over (
            partition by item_id
            order by snapshot_date_utc asc
            rows between 7 preceding and 1 preceding
        )::integer as baseline_days_count,
        round(
            (
                avg(median_entry_gold) over (
                    partition by item_id
                    order by snapshot_date_utc asc
                    rows between 7 preceding and 1 preceding
                )
            )::numeric,
            4
        ) as rolling_7d_avg_gold,
        round(
            (
                stddev_samp(median_entry_gold) over (
                    partition by item_id
                    order by snapshot_date_utc asc
                    rows between 7 preceding and 1 preceding
                )
            )::numeric,
            4
        ) as rolling_7d_std_gold
    from buffered_daily
),

deviations as (
    select
        daily_item_key,
        snapshot_date_utc,
        item_id,
        item_name,
        category,
        liquidity_tier,
        ticks_count,
        median_entry_gold,
        total_est_sold_qty,
        total_est_turnover_gold,
        baseline_days_count,
        rolling_7d_avg_gold,
        rolling_7d_std_gold,
        round(
            (
                (median_entry_gold - rolling_7d_avg_gold)::numeric
                / nullif(rolling_7d_avg_gold::numeric, 0)
            ) * 100.0,
            2
        ) as pct_diff_vs_7d,
        round(
            (
                (median_entry_gold - rolling_7d_avg_gold)::numeric
                / nullif(rolling_7d_std_gold::numeric, 0)
            ),
            2
        ) as price_z_score
    from rolling_stats
    where snapshot_date_utc >= (max_date - 29)
),

classified as (
    select
        d.*,
        case
            when d.baseline_days_count >= 5
                and d.pct_diff_vs_7d >= 20.0
                and (
                    d.price_z_score >= 2.0
                    or (d.rolling_7d_std_gold = 0 and d.median_entry_gold > d.rolling_7d_avg_gold)
                )
                then 'spike'
            when d.baseline_days_count >= 5
                and d.pct_diff_vs_7d <= -20.0
                and (
                    d.price_z_score <= -2.0
                    or (d.rolling_7d_std_gold = 0 and d.median_entry_gold < d.rolling_7d_avg_gold)
                )
                then 'crash'
            else 'normal'
        end as anomaly_type
    from deviations as d
)

select
    daily_item_key,
    snapshot_date_utc,
    item_id,
    item_name,
    category,
    liquidity_tier,
    ticks_count,
    median_entry_gold,
    total_est_sold_qty,
    total_est_turnover_gold,
    baseline_days_count,
    rolling_7d_avg_gold,
    rolling_7d_std_gold,
    pct_diff_vs_7d,
    price_z_score,
    anomaly_type,
    (anomaly_type in ('spike', 'crash')) as is_anomaly,
    now() as updated_at
from classified