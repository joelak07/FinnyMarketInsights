-- What do customers praise or complain about? One row per month, product and theme. A review that
-- mentions two themes counts once in each.
select
    calendar.month_start,
    product.product_id,
    product.product_name,
    product.brand,
    product.category,
    theme.theme,
    count(*) as reviews,
    round(avg(review.rating), 2) as average_rating,
    count(*) filter (where review.rating >= 4) as positive_reviews,
    count(*) filter (where review.rating <= 2) as negative_reviews
from {{ ref('fct_reviews') }} as review
cross join lateral unnest(review.themes) as theme (theme)
inner join {{ ref('dim_date') }} as calendar on review.event_date = calendar.date_day
inner join {{ ref('dim_product') }} as product
    on review.product_id = product.product_id and product.is_current
cross join {{ ref('report_day') }} as report_day
where review.event_date <= report_day.report_date
group by
    calendar.month_start,
    product.product_id,
    product.product_name,
    product.brand,
    product.category,
    theme.theme
