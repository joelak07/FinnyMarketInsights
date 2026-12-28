select period_type, period_start, category, sum(revenue_share) as total
from {{ ref('mart_brand_share') }}
group by period_type, period_start, category
having abs(sum(revenue_share) - 1) > 0.001
