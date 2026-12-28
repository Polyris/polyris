#!/usr/bin/env python3
"""Run the read-only e2e tests against this checkout's console, with AWS faked by moto.

    make test-e2e-local
    python3 tests/e2e/run_local.py [pytest args …]

The tests in this directory call a deployed platform, so CI cannot run them, and six of them went
stale unnoticed. Here the same tests call the same `main.handler` over HTTP on localhost. Nothing
leaves the machine: moto answers every AWS call, on the tables sam/template.yaml declares, with the
few runs `seed` writes. A deployed platform is still checked before a release: IAM, API Gateway and
Cognito are not here, and the `write` and `smoke` tests need real runs.
"""
import os
import sys
import threading
import zlib
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
from moto import mock_aws

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
CONSOLE = REPO_ROOT / "sam" / "lambdas" / "console_api"


def seed(resource) -> None:
    """`orders` ran on three days; `billing` has one failed run and one that waits for a decision; `finance` waits
    for the asset that `billing` writes."""
    from polyris.coordination import row_write, run_row
    from tests.runs_kit import put_run, put_task
    from tests.specs_kit import deploy_specs, spec

    tokens, registry = (resource.Table(os.environ[name]) for name in ("DYNAMODB_TABLE", "PIPELINES_TABLE"))
    now = datetime.now(timezone.utc)
    names = ("extract", "load", "report")
    more = {"billing": {"report": {"outlets": [{"name": "billing/daily", "uri": ""}]}},
            "finance": {"report": {"wait_for": [{"asset_name": "billing/daily"}]}}}
    fields = {}
    for pipeline in ("orders", "billing", "finance"):
        fields[pipeline] = deploy_specs(resource, pipeline, [
            spec(name, **more.get(pipeline, {}).get(name, {})) for name in names])
        arn = f"arn:aws:states:us-east-1:123456789012:stateMachine:{pipeline}"
        registry.put_item(Item={"pipeline_name": pipeline, "sfn_arn": arn, **fields[pipeline]})
    for pipeline, age, status in (("orders", 0, "success"), ("orders", 1, "success"), ("orders", 2, "success"),
                                  ("billing", 0, "waiting_decision"), ("billing", 1, "failed"),
                                  ("finance", 0, "waiting")):
        started = now - timedelta(days=age, minutes=5 if pipeline == "orders" else 9)
        date = started.strftime("%Y-%m-%d")
        ended = None if status.startswith("waiting") else started + timedelta(minutes=1)
        summary = {"success": 3} if status == "success" else {"success": 2, status: 1}
        # A row's key holds the end of its run's name, so two runs with one end would share their rows.
        suffix = f"{zlib.crc32(f'{pipeline}{age}'.encode()):08x}"
        run = put_run(tokens, pipeline, date, started, suffix=suffix, summary=summary, finished=ended,
                      **{run_row.SPEC_ID: fields[pipeline]["spec_id"]})
        for name in names:
            its = status if name == "report" else "success"
            waits = {"reasons": ["billing/daily: no_fact"]} if its == "waiting" else {}
            key = put_task(tokens, run, name, date, its, started=started, finished=ended, attempt=1, **waits)
            entry = row_write.entry_after(its, now + timedelta(hours=4), started, key)
            if entry is not None:
                tokens.update_item(Key={"execution_name": key}, UpdateExpression="SET attention = :a, attention_at = :t",
                                   ExpressionAttributeValues={":a": entry[0], ":t": entry[1]})


def server() -> ThreadingHTTPServer:
    """`main.handler` behind HTTP, called as API Gateway calls it."""
    import main

    class Handler(BaseHTTPRequestHandler):
        def answer(self) -> None:
            url = urlsplit(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            response = main.handler({
                "rawPath": url.path, "queryStringParameters": dict(parse_qsl(url.query, keep_blank_values=True)),
                "headers": {name.lower(): value for name, value in self.headers.items()},
                "body": self.rfile.read(length).decode() if length else None,
                "requestContext": {"http": {"method": self.command}, "requestId": "local", "stage": "$default"},
            }, None)
            body = (response.get("body") or "").encode()
            self.send_response(response["statusCode"])
            for name, value in {**response.get("headers", {}), "Content-Length": str(len(body))}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_PUT = do_DELETE = answer

        def log_message(self, *_args) -> None:
            """No access log: pytest reports the tests."""

    return ThreadingHTTPServer(("127.0.0.1", 0), Handler)


def main_local(argv) -> int:
    """Start the console, run the tests against it and return pytest's exit code."""
    for name in [n for n in os.environ if n.startswith(("AWS_", "POLYRIS_"))]:
        del os.environ[name]                               # the developer's own account and platform
    os.environ.update(AWS_DEFAULT_REGION="us-east-1", AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull)
    sys.path[:0] = [str(CONSOLE), str(REPO_ROOT)]
    with mock_aws():
        import boto3
        from tests.runs_kit import kit

        os.environ.update({variable: name for variable, (_, name) in kit.TABLES.items()})
        os.environ["DYNAMODB_TABLE"] = os.environ["TOKENS_TABLE"]
        resource = boto3.resource("dynamodb")
        kit.create_tables(resource, dict(kit.TABLES.values()))
        seed(resource)
        console = server()
        threading.Thread(target=console.serve_forever, daemon=True).start()
        os.environ.update(POLYRIS_API_URL=f"http://127.0.0.1:{console.server_port}", POLYRIS_E2E_SEEDED="1")
        try:
            return int(pytest.main([str(HERE), "-m", "not write and not smoke", "-p", "no:cacheprovider", *argv]))
        finally:
            console.shutdown()


if __name__ == "__main__":
    sys.exit(main_local(sys.argv[1:]))
