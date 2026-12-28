select period_type, period_start, category, brand
from {{ ref('mart_brand_share') }}
group by period_type, period_start, category, brand
having count(*) > 1
