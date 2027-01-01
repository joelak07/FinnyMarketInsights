-- How did a brand do in a country in a certain month? One row per month, country, category and
-- brand. The month of the report date only counts the days up to it.
select
    month_start as period_start,
    region,
    country,
    category,
    brand,
    sum(revenue) as revenue,
    sum(units) as units
from {{ ref('agg_country_monthly') }}
where category != 'Unknown' and country != 'Unknown'
group by month_start, region, country, category, brand
