-- Sales per day, product and retailer. The answer tables read this instead of every receipt.
{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key='event_date',
    indexes=[{'columns': ['event_date']}]
) }}
with days as (
    select distinct sales.event_date
    from {{ ref('fct_sales') }} as sales
    {%- if is_incremental() %}
    where not exists (
        select 1
        from {{ this }} as built
        where built.event_date = sales.event_date
            and built.load_id = sales.load_id
            and built.product_key = sales.product_key
    )
    {%- endif %}
)

select
    event_date,
    retailer_id,
    product_id,
    product_key,
    load_id,
    count(*) as lines,
    coalesce(sum(quantity) filter (where line_type = 'sale'), 0) as units_sold,
    coalesce(sum(quantity) filter (where line_type = 'return'), 0) as units_returned,
    sum(net_units) as net_units,
    coalesce(sum(revenue) filter (where line_type = 'sale'), 0) as gross_revenue,
    sum(revenue) as revenue
from {{ ref('fct_sales') }}
where event_date in (select days.event_date from days)
group by event_date, retailer_id, product_id, product_key, load_id
