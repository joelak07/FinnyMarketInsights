# Four images: finny (the default), dashboard, spark, and airflow, which includes all of spark.
FROM python:3.13-slim AS base
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

FROM base AS spark
# Java from its official image. This is the way that image's documentation recommends.
COPY --from=eclipse-temurin:21-jre /opt/java/openjdk /opt/java/openjdk
ENV JAVA_HOME=/opt/java/openjdk PATH=/opt/java/openjdk/bin:$PATH
# PySpark is 456 MB, and PyPI can be very slow for it. This is the same file from Apache, checked
# against PyPI's checksum. Change both lines when the version in requirements-spark.txt changes.
ADD --checksum=sha256:e8c517948eff7088a7aa07449aa8eafa4a15a8d50319de2525a6fd26622476c6 \
  https://archive.apache.org/dist/spark/spark-4.3.0/pyspark-4.3.0.tar.gz /tmp/
RUN pip install --no-cache-dir /tmp/pyspark-4.3.0.tar.gz && rm /tmp/pyspark-4.3.0.tar.gz
COPY requirements-spark.txt ./
RUN pip install --no-cache-dir -r requirements-spark.txt
# Put the connectors inside the image, so Spark never downloads anything when it starts.
COPY docker/fetch_jars.py /tmp/
RUN python /tmp/fetch_jars.py && rm -rf /tmp/fetch_jars.py /tmp/ivy
COPY pyproject.toml ./
COPY src ./src
COPY contracts ./contracts
COPY dbt ./dbt
# Java's libraries keep freed memory for each thread. Two pools instead of dozens keep it small.
ENV PYTHONPATH=/app/src FINNY_DATA=/data FINNY_LAKE=/lake PYTHONUNBUFFERED=1 MALLOC_ARENA_MAX=2
ENTRYPOINT ["python", "-m", "finny"]

# Airflow starts Spark and dbt as ordinary commands in its own container. The alternative, a
# container per task, would give Airflow control of Docker and so of the whole PC.
FROM apache/airflow:slim-3.4.1-python3.13 AS airflow
# The drivers Airflow needs to keep its own records in Postgres.
RUN pip install --no-cache-dir asyncpg psycopg2-binary
USER root
# Spark and dbt keep their own packages, so they can't clash with Airflow's.
RUN python -m venv --without-pip /opt/finny
COPY --from=spark /opt/java/openjdk /opt/java/openjdk
COPY --from=spark /usr/local/lib/python3.13/site-packages /opt/finny/lib/python3.13/site-packages
COPY --from=spark /app /app
COPY airflow/dags /opt/airflow/dags

FROM base AS dashboard
COPY requirements-dashboard.txt ./
RUN pip install --no-cache-dir -r requirements-dashboard.txt
COPY dashboard ./dashboard
COPY pyproject.toml ./
COPY src ./src
COPY contracts ./contracts
COPY assistant ./assistant
# Only this image's own files are needed offline, so no usage statistics are sent.
ENV PYTHONPATH=/app/src PYTHONUNBUFFERED=1 STREAMLIT_BROWSER_GATHER_USAGE_STATS=false STREAMLIT_SERVER_HEADLESS=true \
  STREAMLIT_CLIENT_TOOLBAR_MODE=viewer
CMD ["streamlit", "run", "dashboard/app.py", "--server.address=0.0.0.0", "--server.port=8501"]

FROM base AS finny
COPY pyproject.toml ./
COPY src ./src
COPY contracts ./contracts
ENV PYTHONPATH=/app/src FINNY_DATA=/data PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "-m", "finny"]
