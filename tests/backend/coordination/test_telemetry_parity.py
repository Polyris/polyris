"""ADR #143 §5: Settings → Telemetry shows the ping the sweeper sends.

The sweeper and the console read the same tables, each through its own client,
and build the ping with one function (``polyris.telemetry.build``). This runs
both over one stack and compares what they give.
"""

import io
import json
from datetime import timedelta

from dags import asset, chain, pipeline

from polyris import telemetry
from polyris.coordination.times import format_utc

DATE = "2026-11-12"


class _Accepted(io.BytesIO):
    """The receiver's answer to a ping it stored."""

    status = 202


def test_the_console_shows_the_ping_the_sweeper_sends(world, mocker):
    world.tasks_stream_runs = True
    orders = world.deploy(chain("orders", "extract", "load"))
    world.deploy(chain("refunds", "extract"))
    world.deploy(pipeline("returns", [("load", {})], schedule=[asset("ns/refunds")]))      # push: asset_schedule
    run = world.start_run(orders, DATE)
    world.complete(run, "extract")
    world.complete(run, "load")
    world.start_run(orders, "2026-11-13")                        # still running
    world.clock.advance(days=1)          # the ping counts the runs of the UTC day before it (ADR #143 §8)
    world.resource.Table(world.stack.tables["PipelineTokensTable"]).put_item(Item={
        "execution_name": telemetry.ROW_KEY, "setting": "enable", "installation_id": "3f2c1a4e-8b7d-4c6e-9a1f-2d3b4c5e6f70",
        "installed_at": "2026-11-01", "enabled_at": format_utc(world.clock.read() - timedelta(days=2))})
    urlopen = mocker.patch("urllib.request.urlopen", return_value=_Accepted(b'{"result": "stored"}'))
    shown = world.console_get("/api/telemetry")           # a due ping: its preview is the ping that goes now

    world.sweep()

    sent = json.loads(urlopen.call_args.args[0].data)
    assert sent["pipelines"] == 3 and sent["runs_24h"]["success"] == 1 and sent["runs_24h"]["running"] == 1
    assert sent["first_success_at"] == DATE and sum(sent["tasks_by_type"].values()) == 4
    assert sent["schedules"]["event"] == 1 and sent["features"]["push"] is True
    assert shown["next_ping"] == sent
    assert world.console_get("/api/telemetry")["last_ping"]["body"] == urlopen.call_args.args[0].data.decode()
