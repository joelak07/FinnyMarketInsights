-- Which brands win in which country? Year to date, against the same dates last year. Shares are of
-- one category in one country.
with brands as (
    select
        region,
        country,
        category,
        brand,
        coalesce(sum(revenue) filter (where comparison = 'this year'), 0) as revenue,
        coalesce(sum(revenue) filter (where comparison = 'last year'), 0) as revenue_last_year,
        coalesce(sum(units) filter (where comparison = 'this year'), 0) as units,
        coalesce(sum(units) filter (where comparison = 'last year'), 0) as units_last_year
    from {{ ref('agg_country_monthly') }}
    where comparison is not null and category != 'Unknown'
    group by region, country, category, brand
)

select
    *,
    round(revenue / nullif(revenue_last_year, 0) - 1, 4) as revenue_growth,
    round(revenue / sum(revenue) over market, 5) as revenue_share,
    round(
        100 * (
            revenue / sum(revenue) over market
            - revenue_last_year / sum(revenue_last_year) over market
        ),
        2
    ) as share_change_points
from brands
window market as (partition by country, category)
