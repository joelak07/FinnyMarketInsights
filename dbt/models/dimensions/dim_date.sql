-- One row per calendar day, and how it takes part in this year against last year.
with days as (
    select generate_series(first_day, last_day, interval '1 day')::date as date_day
    from (
        select
            date_trunc('year', min(event_date))::date as first_day,
            (date_trunc('year', max(report_date)) + interval '1 year - 1 day')::date as last_day
        from {{ source('lake', 'day_load') }}
        cross join {{ ref('report_day') }}
        where source = 'sales_line'
    ) as span
)

select
    days.date_day,
    extract(year from days.date_day)::int as year,
    extract(month from days.date_day)::int as month,
    date_trunc('month', days.date_day)::date as month_start,
    trim(to_char(days.date_day, 'Day')) as weekday,
    case
        when days.date_day between date_trunc('year', report_day.report_date)
            and report_day.report_date then 'this year'
        when days.date_day between date_trunc('year', report_day.report_date) - interval '1 year'
            and report_day.report_date - interval '1 year' then 'last year'
    end as comparison
from days
cross join {{ ref('report_day') }} as report_day
