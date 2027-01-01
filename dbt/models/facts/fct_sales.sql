-- One row per product on a receipt. Only days whose sales changed are rebuilt, and each run
-- replaces them in one transaction.
{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key='event_date',
    indexes=[{'columns': ['event_date', 'load_id']}]
) }}
with days as (
    {{ changed_days('sales_line') }}
    {%- if is_incremental() %}
    union
    -- Days where a sale would now match a different product row: an unknown product that is on
    -- the list by now, or a product list that was corrected later.
    select built.event_date
    from (select distinct event_date, product_id, product_key from {{ this }}) as built
    left join {{ ref('dim_product') }} as product
        on built.product_id = product.product_id
        and built.event_date >= product.valid_from
        and built.event_date < product.valid_to
    where built.product_key != coalesce(product.product_key, 'unknown')
    union
    -- The same for stores.
    select built.event_date
    from (select distinct event_date, store_id, retailer_id from {{ this }}) as built
    left join {{ ref('dim_store') }} as store on built.store_id = store.store_id
    where built.retailer_id != coalesce(store.retailer_id, 'unknown')
    {%- endif %}
)

select
    sales.event_id,
    sales.event_date,
    sales.event_time,
    sales.receipt_id,
    sales.store_id,
    coalesce(store.retailer_id, 'unknown') as retailer_id,
    sales.product_id,
    coalesce(product.product_key, 'unknown') as product_key,
    sales.line_type,
    sales.quantity,
    sales.unit_price,
    sales.on_promotion,
    case sales.line_type when 'return' then -1 else 1 end * sales.quantity as net_units,
    case sales.line_type when 'return' then -1 else 1 end * sales.quantity * sales.unit_price
        as revenue,
    day_load.load_id
from {{ source('lake', 'sales_line') }} as sales
inner join {{ source('lake', 'day_load') }} as day_load
    on day_load.source = 'sales_line' and sales.event_date = day_load.event_date
left join {{ ref('dim_store') }} as store on sales.store_id = store.store_id
left join {{ ref('dim_product') }} as product
    on sales.product_id = product.product_id
    and sales.event_date >= product.valid_from
    and sales.event_date < product.valid_to
where sales.event_date in (select days.event_date from days)
