-- Which products sold better this year than last? Same calendar dates in both years.
with totals as (
    select
        product_id,
        product_name,
        brand,
        owner,
        category,
        launch_date,
        coalesce(sum(revenue) filter (where comparison = 'this year'), 0) as revenue,
        coalesce(sum(revenue) filter (where comparison = 'last year'), 0) as revenue_last_year,
        coalesce(sum(net_units) filter (where comparison = 'this year'), 0) as units,
        coalesce(sum(net_units) filter (where comparison = 'last year'), 0) as units_last_year
    from {{ ref('sales_by_day') }}
    where comparison is not null
    group by product_id, product_name, brand, owner, category, launch_date
)

select
    totals.*,
    -- A product launched during either year has no fair comparison, so it gets no growth figure.
    status.is_new,
    case when not status.is_new then round(revenue / nullif(revenue_last_year, 0) - 1, 4) end
        as revenue_growth,
    case when not status.is_new then round(units / nullif(units_last_year, 0) - 1, 4) end
        as units_growth,
    report_day.report_date
from totals
cross join {{ ref('report_day') }} as report_day
cross join lateral (
    select coalesce(
        totals.launch_date > date_trunc('year', report_day.report_date) - interval '1 year', true
    ) as is_new
) as status
