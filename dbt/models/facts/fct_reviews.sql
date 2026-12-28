-- One row per review. A theme is found by its words, which are listed in seeds/review_themes.csv.
select
    review.review_id,
    review.event_date,
    review.event_time,
    review.product_id,
    coalesce(product.product_key, 'unknown') as product_key,
    review.retailer_id,
    review.country,
    review.rating,
    review.review_text,
    review.verified_purchase,
    array(
        select theme.theme
        from {{ ref('review_themes') }} as theme
        where review.review_text ~* theme.pattern
        order by theme.theme
    ) as themes
from {{ source('lake', 'product_review') }} as review
left join {{ ref('dim_product') }} as product
    on review.product_id = product.product_id
    and review.event_date >= product.valid_from
    and review.event_date < product.valid_to
