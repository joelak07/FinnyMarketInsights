select earlier.product_id, earlier.valid_from, later.valid_from as next_from
from {{ ref('dim_product') }} as earlier
inner join {{ ref('dim_product') }} as later
    on earlier.product_id = later.product_id
    and earlier.valid_from < later.valid_from
    and earlier.valid_to > later.valid_from
