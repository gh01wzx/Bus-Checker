with facts as (
    select service_date,
        sum(case when stops_observed > 0 then 1 else 0 end) as tracked,
        sum(case when is_cancelled then 1 else 0 end) as cancelled
    from {{ ref('fct_trips') }}
    where route_key is not null and service_date >= {{ test_window_start() }}
    group by 1
),
daily as (
    select service_date, sum(trips_tracked) as tracked, sum(trips_cancelled) as cancelled
    from {{ ref('route_daily') }}
    where service_date >= {{ test_window_start() }} group by 1
),
delivery as (
    select service_date, sum(trips_tracked) as tracked, sum(trips_cancelled) as cancelled
    from {{ ref('service_delivery_hourly') }}
    where service_date >= {{ test_window_start() }} group by 1
),
dates as (
    select service_date from facts union select service_date from daily union select service_date from delivery
)
select dates.service_date
from dates
left join facts as f on f.service_date = dates.service_date
left join daily as d on d.service_date = dates.service_date
left join delivery as v on v.service_date = dates.service_date
where coalesce(d.tracked, 0) <> coalesce(f.tracked, 0)
   or coalesce(d.cancelled, 0) <> coalesce(f.cancelled, 0)
   or coalesce(v.tracked, 0) <> coalesce(f.tracked, 0)
   or coalesce(v.cancelled, 0) <> coalesce(f.cancelled, 0)
