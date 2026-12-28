-- Which brands are doing better overall? Year to date, with each measure on its own.
-- One combined score would hide the trade-offs.
with sales as (
    select * from {{ ref('sales_by_day') }}
    where comparison is not null and brand != 'Unknown'
),

category_price as (
    select category, sum(gross_revenue) / sum(units_sold) as average_price
    from sales
    where comparison = 'this year'
    group by category
),

brands as (
    select
        sales.brand,
        sales.owner,
        sum(revenue) filter (where comparison = 'this year') as revenue,
        sum(revenue) filter (where comparison = 'last year') as revenue_last_year,
        sum(gross_revenue) filter (where comparison = 'this year')
            / sum(units_sold * average_price) filter (where comparison = 'this year')
            as price_index,
        sum(units_returned) filter (where comparison = 'this year')::numeric
            / sum(units_sold) filter (where comparison = 'this year') as return_rate,
        sum(units_returned) filter (where comparison = 'last year')::numeric
            / sum(units_sold) filter (where comparison = 'last year') as return_rate_last_year
    from sales
    inner join category_price using (category)
    group by sales.brand, sales.owner
),

ratings as (
    select
        product.brand,
        avg(review.rating) filter (where calendar.comparison = 'this year') as rating,
        avg(review.rating) filter (where calendar.comparison = 'last year') as rating_last_year,
        count(*) filter (where calendar.comparison = 'this year') as reviews
    from {{ ref('fct_reviews') }} as review
    inner join {{ ref('dim_product') }} as product using (product_key)
    inner join {{ ref('dim_date') }} as calendar on review.event_date = calendar.date_day
    group by product.brand
)

select
    brand,
    owner,
    revenue,
    revenue_last_year,
    round(revenue / revenue_last_year - 1, 4) as revenue_growth,
    round(revenue / sum(revenue) over (), 5) as market_share,
    round(
        100 * (revenue / sum(revenue) over () - revenue_last_year / sum(revenue_last_year) over ()),
        2
    ) as share_change_points,
    -- 1.10 means 10% dearer than the average price in the categories the brand sells in.
    round(price_index, 3) as price_index,
    round(rating, 2) as rating,
    round(rating_last_year, 2) as rating_last_year,
    reviews,
    round(return_rate, 4) as return_rate,
    round(return_rate_last_year, 4) as return_rate_last_year
from brands
left join ratings using (brand)
