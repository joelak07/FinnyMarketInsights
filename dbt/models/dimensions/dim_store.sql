select * from {{ source('lake', 'store_list') }}
