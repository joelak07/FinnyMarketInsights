-- One row per product and period in which its details were unchanged, worked out from the
-- daily product files. A sale of a product that is on no list yet uses the 'unknown' row.
{% set details = ['product_name', 'brand', 'owner', 'category', 'pack_size_ml', 'launch_date'] %}
with compared as (
    select
        *,
        row({{ details | join(', ') }})
            is distinct from
            lag(row({{ details | join(', ') }})) over (partition by product_id order by file_date)
            as is_change
    from {{ source('lake', 'product_list') }}
),

changes as (
    select
        *,
        lead(file_date) over (partition by product_id order by file_date) as next_change
    from compared
    where is_change
)

select
    product_id || '-' || to_char(file_date, 'YYYYMMDD') as product_key,
    product_id,
    {{ details | join(', ') }},
    -- Today's category, for reports that compare two periods.
    last_value(category) over (
        partition by product_id order by file_date
        rows between unbounded preceding and unbounded following
    ) as current_category,
    file_date as valid_from,
    coalesce(next_change, date '9999-12-31') as valid_to,
    next_change is null as is_current
from changes

union all

select
    'unknown', 'unknown', 'Unknown product', 'Unknown', 'Unknown', 'Unknown', null, null,
    'Unknown', date '1900-01-01', date '9999-12-31', true
