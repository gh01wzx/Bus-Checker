with attempts as (
    select *,
        to_timestamp(floor(extract(epoch from started_at) / 300) * 300) as api_slot
    from {{ ref('stg_fetch_runs') }}
),
reference as (
    select current_timestamp as coverage_as_of,
        min(started_local_date) filter (where source = 'api') as first_api_date
    from attempts
)
select
    started_local_date as collection_date,
    feed,
    cast(count(*) as bigint) as attempts,
    cast(sum(case when not is_ok then 1 else 0 end) as bigint) as failures,
    cast(sum(case when status = 'unchanged' then 1 else 0 end) as bigint) as unchanged,
    cast(sum(coalesce(rows_inserted, 0)) as bigint) as rows_inserted,
    cast(sum(coalesce(rows_duplicate, 0)) as bigint) as rows_duplicate,
    cast(sum(coalesce(rows_rejected, 0)) as bigint) as rows_rejected,
    cast(sum(coalesce(payload_bytes, 0)) as bigint) as payload_bytes,
    avg(duration_sec) as avg_duration_sec,
    count(distinct api_slot) filter (
        where source = 'api' and is_ok and api_slot + interval '5 minutes' <= coverage_as_of
    ) as successful_api_slots,
    max(coverage_as_of) as coverage_as_of,
    max(first_api_date) as first_api_date
from attempts
cross join reference
where started_at >= (select max(started_at) from attempts)
    - interval '{{ var("pipeline_volume_days") }} days'
group by 1, 2
