-- Each mart is compared with the population of events eligible for that mart.
with facts as (
    select e.service_date,
        count(*) as routes,
        count(e.stop_key) as stops,
        count(r.route_key) as network
    from {{ ref('fct_stop_events') }} as e
    left join {{ ref('dim_routes') }} as r on r.route_key = e.route_key
    where e.route_key is not null and e.service_date >= {{ test_window_start() }}
    group by 1
),
marts as (
    {% for relation in ('route_daily', 'route_hourly', 'route_delay_histogram', 'stop_daily', 'network_daily') %}
    select service_date, '{{ relation }}' as mart, sum(events) as n
    from {{ ref(relation) }} where service_date >= {{ test_window_start() }} group by 1
    {% if not loop.last %} union all {% endif %}
    {% endfor %}
),
expected as (
    {% for relation in ('route_daily', 'route_hourly', 'route_delay_histogram', 'stop_daily', 'network_daily') %}
    select service_date, '{{ relation }}' as mart,
        {% if relation == 'stop_daily' %} stops
        {% elif relation == 'network_daily' %} network
        {% else %} routes
        {% endif %} as n
    from facts
    {% if not loop.last %} union all {% endif %}
    {% endfor %}
)
select coalesce(m.service_date, e.service_date) as service_date,
    coalesce(m.mart, e.mart) as mart, m.n as actual, e.n as expected
from marts as m
full outer join expected as e on m.service_date = e.service_date and m.mart = e.mart
where coalesce(m.n, 0) <> coalesce(e.n, 0)
