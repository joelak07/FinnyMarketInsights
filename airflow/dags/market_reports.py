"""Load new files, check that nothing was lost, and rebuild the reports.

Every step only does what is new, so running it again changes nothing. If the check fails,
the steps after it don't run and the reports keep their last good version.
"""

from datetime import datetime, timedelta

from airflow.providers.standard.operators.bash import BashOperator
from airflow.sdk import DAG, Param

PYTHON = "/opt/finny/bin/python"
# Set for these commands only, so Airflow itself never sees Spark's packages.
ENVIRONMENT = {
    "PYTHONPATH": "/app/src",
    "PYSPARK_PYTHON": PYTHON,
    "JAVA_HOME": "/opt/java/openjdk",
    "FINNY_DATA": "/data",
    "FINNY_LAKE": "/lake",
    "FINNY_SPARK_MEMORY": "1g",
    "MALLOC_ARENA_MAX": "2",
    "FINNY_POSTGRES_HOST": "postgres",
    "FINNY_POSTGRES_PORT": "5432",
}
DAYS = "--from '{{ params.rebuild_from or '' }}' --to '{{ params.rebuild_to or '' }}'"


def step(task_id: str, command: str, folder: str = "/app") -> BashOperator:
    return BashOperator(
        task_id=task_id,
        bash_command=f"{PYTHON} -m {command}",
        cwd=folder,
        env=ENVIRONMENT,
        append_env=True,
    )


with DAG(
    dag_id="market_reports",
    description="Files and live sales to the analyst's answer tables",
    doc_md=__doc__,
    # When Airflow starts, it also runs the latest missed day. So starting it updates the reports.
    schedule="@daily",
    start_date=datetime(2026, 12, 1),
    catchup=False,
    max_active_runs=1,
    default_args={"retries": 1, "retry_delay": timedelta(seconds=30)},
    params={
        "rebuild_from": Param(
            None, type=["null", "string"], format="date", description="Redo sales from this day"
        ),
        "rebuild_to": Param(
            None, type=["null", "string"], format="date", description="Up to and including this day"
        ),
    },
) as dag:
    (
        step("load_files", f"finny load {DAYS}")
        >> step("check_balance", "finny check --record")
        >> step("copy_to_postgres", f"finny publish {DAYS}")
        >> step("build_and_test_reports", "dbt.cli.main build", folder="/app/dbt")
    )
