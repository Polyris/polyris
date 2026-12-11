"""Producer #1: Lambda that returns a dict — the common case.

Deploy this as `polyris-xcom-extract-dict` Lambda function.
Runtime: python3.12+. No polyris SDK required for this handler.

Task Detail Output tab after run:
    Clean JSON, no banner:
        {
          "rows": 1240,
          "path": "s3://lake/2026-01-01/data.parquet"
        }
"""


def handler(event, _context):
    # `event` carries the run's date, pipeline_name, the DAG's variables as keys
    # of their own, and upstream, which a producer at the head of the DAG lacks.
    run_date = event["current_date"]
    return {
        "rows": 1240,
        "path": f"s3://polyris-demo-lake/{run_date}/events.parquet",
    }
