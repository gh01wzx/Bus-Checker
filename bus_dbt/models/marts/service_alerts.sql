{#- The latest version of every alert seen recently. An alert is "published" while it is still
    in the feed and "active" when one of its active periods covered the last sighting. -#}

with versions as (
    select a.*,
        greatest(a.last_feed_ts, f.feed_ts) as source_last_seen,
        coalesce(a.first_feed_ts, f.feed_ts, a.first_seen_at) as source_first_seen
    from {{ ref('stg_service_alerts') }} as a
    left join {{ ref('stg_fetch_runs') }} as f on f.fetch_id = a.last_fetch_id
),

latest_seen as (
    select max(feed_ts) as latest from {{ ref('stg_fetch_runs') }}
    where feed = 'service_alerts' and is_ok and coalesce(is_full_snapshot, true)
        and (status in ('success', 'empty', 'unchanged') or rows_parsed > 0)
),

ranked as (
    select
        v.*,
        row_number() over (partition by alert_id order by source_last_seen desc nulls last, source_first_seen desc, alert_version_id) as version_rank,
        min(source_first_seen) over (partition by alert_id) as alert_first_seen_at,
        count(*) over (partition by alert_id) as version_count
    from versions as v
),

route_names as (
    select distinct
        x.alert_version_id,
        coalesce(r.route_short_name, x.route_key) as route_name
    from {{ ref('stg_service_alert_entities') }} as x
    left join {{ ref('dim_routes') }} as r on r.route_key = x.route_key
    where x.route_key is not null
),

routes as (
    select
        alert_version_id,
        cast(count(*) as integer) as route_count,
        string_agg(route_name, ', ' order by route_name) as route_list
    from route_names
    group by 1
),

stops as (
    select alert_version_id, cast(count(distinct stop_key) as integer) as stop_count
    from {{ ref('stg_service_alert_entities') }}
    where stop_key is not null
    group by 1
)

select
    c.alert_id,
    c.alert_version_id,
    c.cause,
    c.effect,
    coalesce(c.severity, 'UNKNOWN_SEVERITY') as severity,
    c.header_text,
    c.description_text,
    c.effect_detail,
    c.url,
    c.active_periods,
    c.period_start,
    c.period_end,
    c.alert_first_seen_at as first_seen_at,
    coalesce(c.source_last_seen, c.last_seen_at) as last_seen_at,
    cast(c.version_count as integer) as version_count,
    coalesce(c.source_last_seen between l.latest - interval '10 minutes' and l.latest, false) as is_published,
    coalesce(c.source_last_seen between l.latest - interval '10 minutes' and l.latest, false)
        and {{ alert_active_at('c.active_periods', 'l.latest') }} as is_active,
    l.latest as as_of,
    coalesce(rt.route_count, 0) as route_count,
    rt.route_list,
    coalesce(st.stop_count, 0) as stop_count
from ranked as c
cross join latest_seen as l
left join routes as rt on rt.alert_version_id = c.alert_version_id
left join stops as st on st.alert_version_id = c.alert_version_id
where c.version_rank = 1
    and coalesce(c.source_last_seen, c.last_seen_at) >= coalesce(l.latest, current_timestamp)
        - interval '{{ var("alert_history_days") }} days'
