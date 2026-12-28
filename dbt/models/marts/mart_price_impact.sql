-- Did a price change help or hurt? Units and revenue in the 28 days before and after a change in
-- the regular price, against the other brands in the category at the same retailer. Those brands
-- show what would have happened anyway, for example because of the season.
{% set window_days = 28 %}
with prices as (
    select
        *,
        lag(on_promotion) over (partition by product_id, retailer_id order by valid_from)
            as follows_promotion
    from {{ ref('dim_price') }}
),

regular as (
    select
        product_id,
        retailer_id,
        price,
        follows_promotion,
        valid_from::date as change_date,
        lag(price) over (partition by product_id, retailer_id order by valid_from) as old_price
    from prices
    where not on_promotion
),

changes as (
    select
        regular.product_id,
        regular.retailer_id,
        regular.change_date,
        regular.old_price,
        regular.price as new_price,
        -- The new price only showed when a promotion ended. Sales fall then anyway, so leave
        -- these rows out when judging the price change itself.
        regular.follows_promotion,
        product.product_name,
        product.brand,
        product.category
    from regular
    inner join {{ ref('dim_product') }} as product
        on regular.product_id = product.product_id and product.is_current
    cross join {{ ref('report_day') }} as report_day
    where regular.price != regular.old_price
        -- Without a full period on both sides the comparison would be unfair.
        and regular.change_date + {{ window_days }} - 1 <= report_day.report_date
),

category_daily as (
    select event_date, retailer_id, category, sum(net_units) as units, sum(revenue) as revenue
    from {{ ref('sales_by_day') }}
    group by event_date, retailer_id, category
),

brand_daily as (
    select event_date, retailer_id, category, brand, sum(net_units) as units, sum(revenue) as revenue
    from {{ ref('sales_by_day') }}
    group by event_date, retailer_id, category, brand
),

others_daily as (
    select
        brand_daily.event_date,
        brand_daily.retailer_id,
        brand_daily.category,
        brand_daily.brand,
        category_daily.units - brand_daily.units as units,
        category_daily.revenue - brand_daily.revenue as revenue
    from brand_daily
    inner join category_daily using (event_date, retailer_id, category)
),

own as (
    select
        changes.product_id,
        changes.retailer_id,
        changes.change_date,
        sum(sales.net_units) filter (where sales.event_date < changes.change_date) as units_before,
        sum(sales.net_units) filter (where sales.event_date >= changes.change_date) as units_after,
        sum(sales.revenue) filter (where sales.event_date < changes.change_date) as revenue_before,
        sum(sales.revenue) filter (where sales.event_date >= changes.change_date) as revenue_after
    from changes
    inner join {{ ref('agg_sales_daily') }} as sales
        on changes.product_id = sales.product_id
        and changes.retailer_id = sales.retailer_id
        and sales.event_date >= changes.change_date - {{ window_days }}
        and sales.event_date < changes.change_date + {{ window_days }}
    group by changes.product_id, changes.retailer_id, changes.change_date
),

-- Worked out once per brand and date, because all of a brand's products share it.
others as (
    select
        changes.brand,
        changes.category,
        changes.retailer_id,
        changes.change_date,
        sum(sales.units) filter (where sales.event_date < changes.change_date) as units_before,
        sum(sales.units) filter (where sales.event_date >= changes.change_date) as units_after,
        sum(sales.revenue) filter (where sales.event_date < changes.change_date) as revenue_before,
        sum(sales.revenue) filter (where sales.event_date >= changes.change_date) as revenue_after
    from (select distinct brand, category, retailer_id, change_date from changes) as changes
    inner join others_daily as sales
        on changes.brand = sales.brand
        and changes.category = sales.category
        and changes.retailer_id = sales.retailer_id
        and sales.event_date >= changes.change_date - {{ window_days }}
        and sales.event_date < changes.change_date + {{ window_days }}
    group by changes.brand, changes.category, changes.retailer_id, changes.change_date
)

select
    changes.*,
    round(changes.new_price / changes.old_price - 1, 4) as price_change,
    own.units_before,
    own.units_after,
    own.revenue_before,
    own.revenue_after,
    others.units_before as others_units_before,
    others.units_after as others_units_after,
    others.revenue_before as others_revenue_before,
    others.revenue_after as others_revenue_after,
    round(own.units_after / nullif(own.units_before, 0) - 1, 4) as units_change,
    round(others.units_after / nullif(others.units_before, 0) - 1, 4) as others_units_change,
    round(own.revenue_after / nullif(own.revenue_before, 0) - 1, 4) as revenue_change,
    round(others.revenue_after / nullif(others.revenue_before, 0) - 1, 4) as others_revenue_change
from changes
inner join own using (product_id, retailer_id, change_date)
inner join others using (brand, category, retailer_id, change_date)
