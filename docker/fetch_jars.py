"""Download the connectors for Spark into its own folder. Runs during the image build."""

import re
import shutil
from importlib.metadata import version
from pathlib import Path

import pyspark
from pyspark.sql import SparkSession

SCALA = "2.13"
spark_version = version("pyspark")
short = ".".join(spark_version.split(".")[:2])
packages = [
    f"io.delta:delta-spark_{short}_{SCALA}:{version('delta-spark')}",
    f"org.apache.spark:spark-sql-kafka-0-10_{SCALA}:{spark_version}",
    f"org.apache.spark:spark-avro_{SCALA}:{spark_version}",
    "org.postgresql:postgresql:42.7.15",
]
(
    SparkSession.builder.master("local[1]")
    .config("spark.jars.packages", ",".join(packages))
    .config("spark.jars.ivy", "/tmp/ivy")
    .getOrCreate()
    .stop()
)


def library(jar: str) -> str:
    """The name without the version: jackson-core-2.21.2.jar gives jackson-core."""
    return re.sub(r"-\d[^/]*\.jar$", "", jar)


target = Path(pyspark.__file__).parent / "jars"
present = {library(jar.name) for jar in target.glob("*.jar")}
for jar in sorted(Path("/tmp/ivy/jars").glob("*.jar")):
    # Ivy names files group_artifact-version.jar.
    name = jar.name.split("_", 1)[1]
    # Spark's own version wins. With two versions, the one Java loads depends on file order.
    if library(name) not in present:
        shutil.copy(jar, target / name)
        print("added", name)
