{# Users that can only read: `reader` for the dashboard, `monitor` for Grafana, and `assistant`
   for queries written by the model.
   Postgres has no "create role if not exists". #}
{% macro create_users() -%}
do $$
declare
    name text;
begin
    foreach name in array array['reader', 'monitor', 'assistant'] loop
        if not exists (select 1 from pg_roles where rolname = name) then
            execute format('create role %I login password %L connection limit 20', name, name);
        end if;
        execute format('alter role %I set statement_timeout = %L', name,
            case name when 'assistant' then '5s' else '15s' end);
        execute format('alter role %I set default_transaction_read_only = on', name);
    end loop;
    -- So a query works with or without the schema's name.
    alter role assistant set search_path = marts;
end
$$
{%- endmacro %}
