with facts as (
    select service_date, trip_id from {{ ref('fct_trips') }}
    where is_cancelled and service_date >= {{ test_window_start() }}
),
details as (
    select service_date, trip_id from {{ ref('cancelled_trips') }}
    where service_date >= {{ test_window_start() }}
),
missing as (select * from facts except all select * from details),
extra as (select * from details except all select * from facts)
select * from missing
union all
select * from extra
