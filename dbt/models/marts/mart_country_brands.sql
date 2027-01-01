-- Which brands win in which country? Year to date, against the same dates last year. Shares are of
-- one category in one country. The last four columns are sums, so that a rating or return rate can be
-- worked out for any group of rows.
with brands as (
    select
        region,
        country,
        category,
        brand,
        coalesce(sum(revenue) filter (where comparison = 'this year'), 0) as revenue,
        coalesce(sum(revenue) filter (where comparison = 'last year'), 0) as revenue_last_year,
        coalesce(sum(units) filter (where comparison = 'this year'), 0) as units,
        coalesce(sum(units) filter (where comparison = 'last year'), 0) as units_last_year,
        coalesce(sum(units_sold) filter (where comparison = 'this year'), 0) as units_sold,
        coalesce(sum(units_returned) filter (where comparison = 'this year'), 0) as units_returned
    from {{ ref('agg_country_monthly') }}
    where comparison is not null and category != 'Unknown' and country != 'Unknown'
    group by region, country, category, brand
),

reviews as (
    select
        review.country,
        product.category,
        product.brand,
        count(*) as reviews,
        sum(review.rating) as stars
    from {{ ref('fct_reviews') }} as review
    inner join {{ ref('dim_date') }} as calendar on review.event_date = calendar.date_day
    inner join {{ ref('dim_product') }} as product
        on review.product_id = product.product_id and product.is_current
    where calendar.comparison = 'this year'
    group by review.country, product.category, product.brand
)

select
    region,
    country,
    category,
    brand,
    revenue,
    revenue_last_year,
    units,
    units_last_year,
    round(revenue / nullif(revenue_last_year, 0) - 1, 4) as revenue_growth,
    round(revenue / sum(revenue) over market, 5) as revenue_share,
    round(
        100 * (
            revenue / sum(revenue) over market
            - revenue_last_year / sum(revenue_last_year) over market
        ),
        2
    ) as share_change_points,
    units_sold,
    units_returned,
    coalesce(reviews, 0) as reviews,
    coalesce(stars, 0) as stars
from brands
left join reviews using (country, category, brand)
window market as (partition by country, category)
