-- Which brands are losing market share? Each brand's part of its category, by month and for the
-- year to date, against the same calendar dates a year before.
with report as (
    select report_date from {{ ref('report_day') }}
),

daily as (
    select event_date, brand, category, sum(revenue) as revenue, sum(net_units) as units
    from {{ ref('sales_by_day') }}
    where category != 'Unknown'
    group by event_date, brand, category
),

-- Every day counts once as itself, and once as "a year ago" for the matching day.
paired as (
    select event_date as day, brand, category, revenue, units, 0 as revenue_before, 0 as units_before
    from daily
    union all
    select (event_date + interval '1 year')::date, brand, category, 0, 0, revenue, units
    from daily
),

periods as (
    select 'month' as period_type, date_trunc('month', day)::date as period_start, paired.*
    from paired
    union all
    select 'year to date', date_trunc('year', day)::date, paired.*
    from paired
    cross join report
    where day >= date_trunc('year', report.report_date)
),

brands as (
    select
        period_type,
        period_start,
        category,
        brand,
        sum(revenue) as revenue,
        sum(revenue_before) as revenue_last_year,
        sum(units) as units,
        sum(units_before) as units_last_year
    from periods
    cross join report
    where periods.day <= report.report_date
    group by period_type, period_start, category, brand
),

shares as (
    select
        *,
        sum(revenue) over category_total as category_revenue,
        sum(revenue_last_year) over category_total as category_revenue_last_year,
        revenue / nullif(sum(revenue) over category_total, 0) as share,
        units / nullif(sum(units) over category_total, 0) as unit_share,
        revenue_last_year / nullif(sum(revenue_last_year) over category_total, 0)
            as share_last_year,
        units_last_year / nullif(sum(units_last_year) over category_total, 0)
            as unit_share_last_year
    from brands
    window category_total as (partition by period_type, period_start, category)
)

select
    period_type,
    period_start,
    category,
    brand,
    revenue,
    category_revenue,
    revenue_last_year,
    category_revenue_last_year,
    units,
    units_last_year,
    round(share, 5) as revenue_share,
    round(share_last_year, 5) as revenue_share_last_year,
    round(100 * (share - share_last_year), 2) as share_change_points,
    round(unit_share, 5) as unit_share,
    round(unit_share_last_year, 5) as unit_share_last_year,
    round(100 * (unit_share - unit_share_last_year), 2) as unit_share_change_points
from shares
