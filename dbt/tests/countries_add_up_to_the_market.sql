-- No sale may get lost on the way to the country tables. Only those of unknown stores are left out.
with whole as (
    select sum(revenue) - (
        select coalesce(sum(revenue), 0) from {{ ref('agg_country_monthly') }}
        where comparison = 'this year' and country = 'Unknown'
    ) as revenue
    from {{ ref('sales_by_day') }}
    where comparison = 'this year'
)

select whole.revenue, country.revenue as countries, region.revenue as regions
from whole
cross join (select sum(revenue) as revenue from {{ ref('mart_country_scorecard') }}) as country
cross join (select sum(revenue) as revenue from {{ ref('mart_region_scorecard') }}) as region
where country.revenue is distinct from whole.revenue
    or region.revenue is distinct from whole.revenue
