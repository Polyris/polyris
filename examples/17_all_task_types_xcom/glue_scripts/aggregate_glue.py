"""Glue ETL (Spark) — reads transform via xcom.get, aggregates, pushes silver stats.

Deploy this as the ``ScriptLocation`` of a Glue Spark job named
``polyris-test-xcom-all-aggregate-glue``:
    Command:
      Name: glueetl
      PythonVersion: "3"
    GlueVersion: "5.0"     # Python 3.11 — matches polyris requires-python >=3.11.

Install the polyris SDK as ``transform_spark`` does, with ``--extra-py-files``
pointing at an S3 wheel::

    DefaultArguments:
      "--extra-py-files": "s3://<bucket>/polyris-1.4.0-py3-none-any.whl"

IAM (identical to transform_spark):
    - AWSGlueServiceRole
    - PolyrisTaskReadPolicy   (xcom.get from upstream)
    - PolyrisTaskWritePolicy  (xcom.push scoped to output#*)

Task Detail Output tab after run (green card):
    {"silver_count": 250, "s3_silver": "s3://polyris-lake/2026-09-18/silver.parquet"}
"""
import os
import sys

from awsglue.context import GlueContext  # type: ignore[import-not-found]
from awsglue.utils import getResolvedOptions  # type: ignore[import-not-found]
from pyspark.context import SparkContext  # type: ignore[import-not-found]

from polyris import xcom


# Wrapper injects POLYRIS_* as `--NAME value` arguments (see run_task SFN
# template). getResolvedOptions parses them into a dict but does NOT populate
# os.environ — xcom.push()/xcom.get() read from env, so we mirror explicitly.
_args = getResolvedOptions(
    sys.argv,
    [
        "JOB_NAME",
        "POLYRIS_PIPELINE_NAME",
        "POLYRIS_RUN_DATE",
        "POLYRIS_TOKENS_TABLE",
        "POLYRIS_TASK_NAME",
        "POLYRIS_WRAPPER_RUN_ID",
        "layer",
    ],
)
for _k in ("POLYRIS_TASK_NAME", "POLYRIS_WRAPPER_RUN_ID",
           "POLYRIS_TOKENS_TABLE", "POLYRIS_PIPELINE_NAME",
           "POLYRIS_RUN_DATE"):
    os.environ[_k] = _args[_k]


def main():
    run_date = os.environ["POLYRIS_RUN_DATE"]

    # Read the upstream Spark job's push output via xcom.
    bronze = xcom.get(None, "transform_spark")
    # bronze = {"bronze_rows": N, "s3_bronze": "s3://..."}

    sc = SparkContext.getOrCreate()
    spark = GlueContext(sc).spark_session

    silver_path = f"s3://polyris-lake/{run_date}/{_args['layer']}.parquet"
    # The sample keeps the aggregation deterministic. (Uncomment when you have real bronze data:)
    # silver = spark.read.parquet(bronze["s3_bronze"]).groupBy("batch_id").count()
    # silver.write.mode("overwrite").parquet(silver_path)
    silver_count = bronze["bronze_rows"] // 60

    _ = spark  # Silence lint about unused local — real ETL would use it.

    xcom.push({"silver_count": silver_count, "s3_silver": silver_path})


if __name__ == "__main__":
    main()
