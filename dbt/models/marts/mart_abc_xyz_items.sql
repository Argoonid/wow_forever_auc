{{ config(
    materialized='table',
    indexes=[
        {'columns': ['item_id'], 'unique': True},
        {'columns': ['abc_xyz_segment']},
        {'columns': ['category']},
    ]
) }}

with date_bounds as (
    select max(snapshot_date_utc) as max_date
    from {{ ref('mart_daily_item_liquidity') }}
),

day_completeness as (
    select
        snapshot_date_utc,
        (max(active_hours_count) >= 18) as is_complete_day
    from {{ ref('mart_daily_item_liquidity') }}
    group by snapshot_date_utc
),

windowed_daily as (
    select
        m.snapshot_date_utc,
        m.item_id,
        d.item_name,
        d.category,
        d.liquidity_tier,
        m.median_entry_gold,
        m.total_est_sold_qty,
        m.total_est_turnover_gold,
        dc.is_complete_day
    from {{ ref('mart_daily_item_liquidity') }} as m
    inner join {{ ref('dim_items') }} as d
        on m.item_id = d.item_id
    inner join day_completeness as dc
        on m.snapshot_date_utc = dc.snapshot_date_utc
    cross join date_bounds as b
    where m.snapshot_date_utc >= (b.max_date - 29)
),

item_stats as (
    select
        item_id,
        max(item_name) as item_name,
        max(category) as category,
        max(liquidity_tier) as liquidity_tier,
        min(snapshot_date_utc) as window_start_date,
        max(snapshot_date_utc) as window_end_date,
        count(*)::integer as observed_days,
        count(*) filter (where is_complete_day)::integer as complete_observed_days,
        count(*) filter (where total_est_sold_qty > 0)::integer as active_days,
        count(*) filter (where is_complete_day and total_est_sold_qty > 0)::integer as complete_active_days,
        coalesce(sum(total_est_sold_qty), 0)::bigint as total_sold_qty,
        round(coalesce(sum(total_est_turnover_gold), 0)::numeric, 2) as total_turnover_gold,
        round(
            coalesce(
                avg(total_est_turnover_gold) filter (where is_complete_day and total_est_sold_qty > 0),
                avg(total_est_turnover_gold) filter (where total_est_sold_qty > 0),
                0
            )::numeric,
            2
        ) as avg_daily_turnover_gold,
        round(avg(median_entry_gold)::numeric, 4) as avg_median_price_gold,
        -- CV спроса считаем строго по полным суткам (>=18ч сбора), чтобы незавершённый UTC-день не завышал волатильность
        case
            when count(*) filter (where is_complete_day) >= 3
                and avg(total_est_turnover_gold) filter (where is_complete_day) > 0
                then round(
                    (
                        coalesce(stddev_samp(total_est_turnover_gold) filter (where is_complete_day), 0)::numeric
                        / nullif((avg(total_est_turnover_gold) filter (where is_complete_day))::numeric, 0)
                    ) * 100.0,
                    2
                )
        end as demand_cv_pct,
        case
            when count(*) >= 2 and avg(median_entry_gold) > 0
                then round(
                    (
                        coalesce(stddev_samp(median_entry_gold), 0)::numeric
                        / nullif(avg(median_entry_gold)::numeric, 0)
                    ) * 100.0,
                    2
                )
        end as price_cv_pct
    from windowed_daily
    group by item_id
),

ranked_sales as (
    select
        s.*,
        case
            when s.total_turnover_gold > 0
                then round(
                    (
                        s.total_turnover_gold::numeric
                        / nullif(sum(s.total_turnover_gold) over (), 0)::numeric
                    ),
                    6
                )
            else 0::numeric
        end as turnover_share,
        case
            when s.total_turnover_gold > 0
                then least(
                    1.0::numeric,
                    round(
                        (
                            sum(s.total_turnover_gold) over (
                                order by s.total_turnover_gold desc, s.item_id asc
                                rows between unbounded preceding and current row
                            )::numeric
                            / nullif(sum(s.total_turnover_gold) over (), 0)::numeric
                        ),
                        6
                    )
                )
        end as cum_turnover_share
    from item_stats as s
),

classified as (
    select
        r.*,
        case
            when r.total_turnover_gold <= 0 then 'No Sales'
            when r.cum_turnover_share <= 0.80 then 'A'
            when r.cum_turnover_share <= 0.95 then 'B'
            else 'C'
        end as abc_group,
        -- Пороги 45% / 75% откалиброваны по 28-дневному профилю маркетплейса (p25≈43%, p75≈81% у группы A из-за недельного цикла)
        case
            when r.total_turnover_gold <= 0 or r.complete_active_days < 3 or r.demand_cv_pct is null
                then 'Low Activity'
            when r.demand_cv_pct <= 45.0 then 'X'
            when r.demand_cv_pct <= 75.0 then 'Y'
            else 'Z'
        end as xyz_group
    from ranked_sales as r
)

select
    item_id,
    item_name,
    category,
    liquidity_tier,
    window_start_date,
    window_end_date,
    observed_days,
    active_days,
    total_sold_qty,
    total_turnover_gold,
    avg_daily_turnover_gold,
    avg_median_price_gold,
    demand_cv_pct,
    price_cv_pct,
    turnover_share,
    cum_turnover_share,
    abc_group,
    xyz_group,
    case
        when abc_group = 'No Sales' then 'No Sales'
        when xyz_group = 'Low Activity' then abc_group || '-Low'
        else abc_group || xyz_group
    end as abc_xyz_segment,
    now() as updated_at
from classified