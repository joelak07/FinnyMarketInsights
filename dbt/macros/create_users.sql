{# Two users that can only read: `reader` for the dashboard and `monitor` for Grafana.
   Postgres has no "create role if not exists". #}
{% macro create_users() -%}
do $$
declare
    name text;
begin
    foreach name in array array['reader', 'monitor'] loop
        if not exists (select 1 from pg_roles where rolname = name) then
            execute format('create role %I login password %L connection limit 20', name, name);
        end if;
        execute format('alter role %I set statement_timeout = %L', name, '15s');
        execute format('alter role %I set default_transaction_read_only = on', name);
    end loop;
end
$$
{%- endmacro %}
