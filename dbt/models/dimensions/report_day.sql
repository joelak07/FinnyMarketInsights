-- The last finished simulated day. Every report uses it as "today".
-- A day loaded from a file is complete. A live day is finished once a later sale has arrived.
-- A product list arrives for every day, so a sale dated after the last one has a wrong date. Without
-- this limit, a single sale dated 2099 would move every report to that year.
select
    greatest(
        max(event_date) filter (where from_file),
        max(event_date) - 1
    ) as report_date
from {{ source('lake', 'day_load') }}
where source = 'sales_line'
    and event_date <= (select max(file_date) from {{ source('lake', 'product_list') }})
