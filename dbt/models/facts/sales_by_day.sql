-- Daily sales with product details as they are today, up to the report date.
-- Using today's category for every year means moving a product can't look like growth.
{{ config(materialized='view') }}
select
    daily.event_date,
    calendar.month_start,
    calendar.comparison,
    daily.retailer_id,
    daily.product_id,
    coalesce(product.product_name, 'Unknown product') as product_name,
    coalesce(product.brand, 'Unknown') as brand,
    coalesce(product.owner, 'Unknown') as owner,
    coalesce(product.category, 'Unknown') as category,
    product.launch_date,
    at_sale.category as category_at_sale,
    daily.units_sold,
    daily.units_returned,
    daily.net_units,
    daily.gross_revenue,
    daily.revenue
from {{ ref('agg_sales_daily') }} as daily
inner join {{ ref('dim_date') }} as calendar on daily.event_date = calendar.date_day
cross join {{ ref('report_day') }} as report_day
left join {{ ref('dim_product') }} as product
    on daily.product_id = product.product_id and product.is_current
left join {{ ref('dim_product') }} as at_sale on daily.product_key = at_sale.product_key
where daily.event_date <= report_day.report_date
