-- For each month, brand and category, the countries and the unknown stores together must be the
-- whole market.
with countries as (
    select period_start, category, brand, sum(revenue) as revenue, sum(units) as units
    from (
        select period_start, category, brand, revenue, units from {{ ref('mart_country_months') }}
        union all
        select month_start, category, brand, revenue, units from {{ ref('agg_country_monthly') }}
        where country = 'Unknown' and category != 'Unknown'
    ) as sales
    group by period_start, category, brand
),

whole as (
    select period_start, category, brand, revenue, units
    from {{ ref('mart_brand_share') }}
    where period_type = 'month' and (revenue != 0 or units != 0)
)

select *
from whole
full join countries using (period_start, category, brand)
where whole.revenue is distinct from countries.revenue
    or whole.units is distinct from countries.units
