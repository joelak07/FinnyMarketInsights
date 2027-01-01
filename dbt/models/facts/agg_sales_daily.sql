-- Sales per day, product and retailer. The answer tables read this instead of every receipt.
{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key='event_date',
    indexes=[{'columns': ['event_date']}]
) }}
with days as (
    {%- if is_incremental() %}
    -- With the number of lines, because a sale can move to a retailer or product that has others.
    select distinct changed.event_date
    from (
        select event_date, retailer_id, product_id, product_key, load_id, count(*) as lines
        from {{ ref('fct_sales') }}
        group by event_date, retailer_id, product_id, product_key, load_id
        except
        select event_date, retailer_id, product_id, product_key, load_id, lines
        from {{ this }}
    ) as changed
    {%- else %}
    select distinct event_date from {{ ref('fct_sales') }}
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
