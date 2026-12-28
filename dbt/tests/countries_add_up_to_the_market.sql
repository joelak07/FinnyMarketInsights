-- No sale may get lost on the way to the country tables, for example through an unknown store.
with whole as (
    select sum(revenue) as revenue from {{ ref('sales_by_day') }} where comparison = 'this year'
)

select whole.revenue, country.revenue as countries, region.revenue as regions
from whole
cross join (select sum(revenue) as revenue from {{ ref('mart_country_scorecard') }}) as country
cross join (select sum(revenue) as revenue from {{ ref('mart_region_scorecard') }}) as region
where country.revenue is distinct from whole.revenue
    or region.revenue is distinct from whole.revenue
