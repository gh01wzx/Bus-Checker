with source_keys as (
    select distinct service_date, trip_id, stop_event_key
    from {{ ref('stg_trip_updates') }}
    where is_observed and stop_delay_sec is not null and stop_event_key is not null
      and service_date >= greatest({{ test_window_start() }}, {{ raw_retained_since() }})
),
modelled as (
    select service_date, trip_id, stop_event_key from {{ ref('fct_stop_events') }}
    where service_date >= greatest({{ test_window_start() }}, {{ raw_retained_since() }})
),
missing as (select * from source_keys except all select * from modelled),
extra as (select * from modelled except all select * from source_keys)
select * from missing
union all
select * from extra
