{% snapshot snap_items_meta %}

{{
    config(
        schema='snapshots',
        unique_key='item_id',
        strategy='check',
        check_cols=['category', 'vendor_sell_price', 'is_hidden'],
        hard_deletes='invalidate'
    )
}}

select
    item_id,
    name as item_name,
    category,
    vendor_sell_price,
    is_hidden,
    is_active_pool,
    max_stack,
    updated_at
from {{ source('wow_raw', 'items_meta') }}

{% endsnapshot %}