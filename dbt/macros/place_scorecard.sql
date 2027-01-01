{# One row per country or region: this year against the same dates last year. #}
{% macro place_scorecard(place) -%}
{% set names = 'region, country' if place == 'country' else 'region' %}
with sales as (
    select
        {{ names }},
        {%- if place == 'region' %}
        count(distinct country) as countries,
        {%- endif %}
        sum(revenue) filter (where comparison = 'this year') as revenue,
        sum(revenue) filter (where comparison = 'last year') as revenue_last_year,
        sum(units) filter (where comparison = 'this year') as units,
        sum(units) filter (where comparison = 'last year') as units_last_year,
        sum(units_returned) filter (where comparison = 'this year')::numeric
            / sum(units_sold) filter (where comparison = 'this year') as return_rate
    from {{ ref('agg_country_monthly') }}
    where country != 'Unknown'
    group by {{ names }}
),

top_brands as (
    select distinct on ({{ place }}) {{ place }}, brand as top_brand
    from {{ ref('agg_country_monthly') }}
    where comparison = 'this year' and brand != 'Unknown'
    group by {{ place }}, brand
    order by {{ place }}, sum(revenue) desc
),

places as (
    select distinct country, region from {{ ref('dim_store') }}
),

ratings as (
    select places.{{ place }}, avg(review.rating) as rating, count(*) as reviews
    from {{ ref('fct_reviews') }} as review
    inner join places on review.country = places.country
    inner join {{ ref('dim_date') }} as calendar on review.event_date = calendar.date_day
    where calendar.comparison = 'this year'
    group by places.{{ place }}
)

select
    {{ names }},
    {%- if place == 'region' %}
    countries,
    {%- endif %}
    revenue,
    revenue_last_year,
    round(revenue / revenue_last_year - 1, 4) as revenue_growth,
    round(revenue / sum(revenue) over (), 5) as revenue_share,
    units,
    round(units / units_last_year - 1, 4) as units_growth,
    top_brand,
    round(rating, 2) as rating,
    coalesce(reviews, 0) as reviews,
    round(return_rate, 4) as return_rate
from sales
left join top_brands using ({{ place }})
left join ratings using ({{ place }})
{%- endmacro %}
