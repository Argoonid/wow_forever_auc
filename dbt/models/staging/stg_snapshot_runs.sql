with src as (
    select *
    from {{ source('wow_raw', 'snapshot_runs') }}
)

select
    id as snapshot_id,
    source,
    snapshot_ts,
    (snapshot_ts at time zone 'UTC')::date as snapshot_date_utc,
    extract(hour from (snapshot_ts at time zone 'UTC'))::smallint as hour_utc,
    extract(isodow from (snapshot_ts at time zone 'UTC'))::smallint as iso_dow_utc,
    gap_minutes,
    coalesce(is_continuous, true) as is_continuous,
    coalesce(tracked_items_count, 0) as tracked_items_count
from src
where source = '{{ var("active_source") }}'
  and id >= {{ var("min_snapshot_id") }}