-- The copied sales, the fact table and the daily totals must agree on every day.
with source_days as (
    select
        event_date,
        count(*) as lines,
        sum(case line_type when 'return' then -1 else 1 end * quantity * unit_price) as revenue
    from {{ source('lake', 'sales_line') }}
    group by event_date
),

fact_days as (
    select event_date, count(*) as lines, sum(revenue) as revenue
    from {{ ref('fct_sales') }}
    group by event_date
),

total_days as (
    select event_date, sum(lines) as lines, sum(revenue) as revenue
    from {{ ref('agg_sales_daily') }}
    group by event_date
)

select *
from source_days
full join fact_days using (event_date)
full join total_days using (event_date)
where (source_days.lines, source_days.revenue) is distinct from (fact_days.lines, fact_days.revenue)
    or (source_days.lines, source_days.revenue)
    is distinct from (total_days.lines, total_days.revenue)
