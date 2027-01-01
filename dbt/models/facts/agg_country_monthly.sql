-- Sales per month, country and product, with product details as they are today. The month that the
-- report date falls in has two rows for last year: the days that are compared, and the rest.
-- Sales of a store that is on no list yet are in the country 'Unknown'.
select
    calendar.month_start,
    calendar.comparison,
    coalesce(store.region, 'Unknown') as region,
    coalesce(store.country, 'Unknown') as country,
    sales.product_id,
    coalesce(product.brand, 'Unknown') as brand,
    coalesce(product.category, 'Unknown') as category,
    coalesce(sum(sales.quantity) filter (where sales.line_type = 'sale'), 0) as units_sold,
    coalesce(sum(sales.quantity) filter (where sales.line_type = 'return'), 0) as units_returned,
    sum(sales.net_units) as units,
    sum(sales.revenue) as revenue
from {{ ref('fct_sales') }} as sales
inner join {{ ref('dim_date') }} as calendar on sales.event_date = calendar.date_day
left join {{ ref('dim_store') }} as store on sales.store_id = store.store_id
cross join {{ ref('report_day') }} as report_day
left join {{ ref('dim_product') }} as product
    on sales.product_id = product.product_id and product.is_current
where sales.event_date <= report_day.report_date
group by
    calendar.month_start,
    calendar.comparison,
    store.region,
    store.country,
    sales.product_id,
    product.brand,
    product.category
