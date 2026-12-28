-- One row per product, retailer and period in which the price was unchanged.
select
    event_id as price_key,
    product_id,
    retailer_id,
    new_price as price,
    on_promotion,
    event_time as valid_from,
    coalesce(
        lead(event_time) over (partition by product_id, retailer_id order by event_time, event_id),
        'infinity'
    ) as valid_to
from {{ source('lake', 'price_change') }}
