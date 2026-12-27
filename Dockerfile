# Two images that share their first layers: finny (the default) and spark.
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
COPY requirements-spark.txt ./
RUN pip install --no-cache-dir /tmp/pyspark-4.3.0.tar.gz -r requirements-spark.txt \
  && rm /tmp/pyspark-4.3.0.tar.gz
# Put the connectors inside the image, so Spark never downloads anything when it starts.
COPY docker/fetch_jars.py /tmp/
RUN python /tmp/fetch_jars.py && rm -rf /tmp/fetch_jars.py /tmp/ivy
COPY pyproject.toml ./
COPY src ./src
COPY contracts ./contracts
ENV PYTHONPATH=/app/src FINNY_DATA=/data FINNY_LAKE=/lake PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "-m", "finny"]

FROM base AS finny
COPY pyproject.toml ./
COPY src ./src
COPY contracts ./contracts
ENV PYTHONPATH=/app/src FINNY_DATA=/data PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "-m", "finny"]
