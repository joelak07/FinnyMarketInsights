-- The last finished simulated day. Every report uses it as "today".
-- A day loaded from a file is complete. A live day is finished once a later sale has arrived.
select
    greatest(
        max(event_date) filter (where from_file),
        max(event_date) - 1
    ) as report_date
from {{ source('lake', 'day_load') }}
where source = 'sales_line'
