{# The days whose source rows changed since this model was last built, for incremental models. #}
{% macro changed_days(source_name) -%}
    select day_load.event_date
    from {{ source('lake', 'day_load') }} as day_load
    where day_load.source = '{{ source_name }}'
    {%- if is_incremental() %}
        and not exists (
            select 1
            from {{ this }} as built
            where built.event_date = day_load.event_date and built.load_id = day_load.load_id
        )
    {%- endif %}
{%- endmacro %}
