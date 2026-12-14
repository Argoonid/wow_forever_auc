select
    daily_item_key,
    min_entry_gold,
    median_entry_gold,
    max_entry_gold,
    total_est_sold_qty
from {{ ref('mart_daily_item_liquidity') }}
where min_entry_gold <= 0
   or min_entry_gold > median_entry_gold
   or median_entry_gold > max_entry_gold
   or total_est_sold_qty < 0