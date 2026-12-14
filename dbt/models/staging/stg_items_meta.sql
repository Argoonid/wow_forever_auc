with src as (
    select *
    from {{ source('wow_raw', 'items_meta') }}
)

select
    item_id,
    coalesce(nullif(btrim(name), ''), 'Item_' || item_id::text) as item_name,
    coalesce(nullif(btrim(category), ''), 'unknown') as category,
    coalesce(max_stack, 20) as max_stack,
    coalesce(vendor_sell_price, 0) as vendor_sell_price_copper,
    round(coalesce(vendor_sell_price, 0)::numeric / 10000.0, 4) as vendor_sell_price_gold,
    coalesce(tsm_market_value, 0) as tsm_market_value_copper,
    round(coalesce(tsm_market_value, 0)::numeric / 10000.0, 4) as tsm_market_value_gold,
    coalesce(tsm_historical_value, 0) as tsm_historical_value_copper,
    round(coalesce(tsm_historical_value, 0)::numeric / 10000.0, 4) as tsm_historical_value_gold,
    coalesce(tsm_sale_rate, 0.0) as tsm_sale_rate,
    coalesce(is_active_pool, false) as is_active_pool,
    coalesce(velocity_score, 0.0) as velocity_score,
    coalesce(meta_resolved, false) as meta_resolved,
    icon_name,
    updated_at
from src
where not coalesce(is_hidden, false)