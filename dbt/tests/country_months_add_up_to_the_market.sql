-- For each month, brand and category, the countries together must be the whole market.
with countries as (
    select period_start, category, brand, sum(revenue) as revenue, sum(units) as units
    from {{ ref('mart_country_months') }}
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
