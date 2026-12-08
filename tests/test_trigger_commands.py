import json
import re

import pytest
import yaml
from conftest import TRIGGER_ID, FakeAPI
from rich.text import Text
from typer.testing import CliRunner

from ebs_cli.cli import app
from ebs_cli.errors import CLIError


def test_trigger_list_passes_bounds_and_filters(runner: CliRunner, fake_api: FakeAPI) -> None:
    result = runner.invoke(
        app, ["triggers", "list", "--limit", "7", "--offset", "3", "--disabled"], env={"COLUMNS": "180"}
    )

    assert result.exit_code == 0, result.output
    assert fake_api.calls == [("list_triggers", {"limit": 7, "offset": 3, "enabled": False})]
    assert "data-ready" in result.stdout
    assert "Triggers" in result.stdout
    assert "Live event stream" in result.stdout
    # Rich folds long URLs across lines; assert wrap-tolerantly by keeping
    # only printable ASCII (drops whitespace and table borders).
    stream_flat = re.sub(r"[^!-~]", "", result.stdout)
    assert f"https://api.example.test/api/v1/triggers/{TRIGGER_ID}/stream" in stream_flat


def test_trigger_list_json_is_stable(runner: CliRunner, fake_api: FakeAPI) -> None:
    first = runner.invoke(app, ["triggers", "list", "--json"])
    second = runner.invoke(app, ["triggers", "list", "--json"])

    assert first.exit_code == second.exit_code == 0
    assert first.stdout == second.stdout
    body = json.loads(first.stdout)
    assert body["items"][0]["id"] == str(TRIGGER_ID)
    assert body["total"] == 1
    assert first.stdout.startswith('{"items":')


def test_trigger_show_and_lifecycle_commands(runner: CliRunner, fake_api: FakeAPI) -> None:
    shown = runner.invoke(app, ["triggers", "show", str(TRIGGER_ID)])
    enabled = runner.invoke(app, ["triggers", "enable", str(TRIGGER_ID), "--json"])
    disabled = runner.invoke(app, ["triggers", "disable", str(TRIGGER_ID)])

    assert shown.exit_code == enabled.exit_code == disabled.exit_code == 0
    assert "Project" in shown.stdout
    assert "Live event stream" in shown.stdout
    # Rich folds long URLs across lines; assert wrap-tolerantly.
    shown_flat = re.sub(r"[^!-~]", "", shown.stdout)
    assert f"https://api.example.test/api/v1/triggers/{TRIGGER_ID}/stream" in shown_flat
    assert fake_api.calls == [
        ("get_trigger", TRIGGER_ID),
        ("set_trigger_enabled", TRIGGER_ID, True),
        ("set_trigger_enabled", TRIGGER_ID, False),
    ]
    assert json.loads(enabled.stdout)["enabled"] is True


def test_trigger_stream_follows_and_prints_each_event_line(runner: CliRunner, fake_api: FakeAPI) -> None:
    result = runner.invoke(app, ["triggers", "stream", str(TRIGGER_ID)])

    assert result.exit_code == 0, result.output
    assert fake_api.calls == [("stream_events", TRIGGER_ID)]
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert len(lines) == 2
    assert all(json.loads(line)["trigger_id"] == str(TRIGGER_ID) for line in lines)
    # The attach confirmation goes to standard error only.
    assert "attached" in result.stderr
    for line in lines:
        assert line not in result.stderr


def test_trigger_stream_quiet_suppresses_the_attach_confirmation(
    runner: CliRunner, fake_api: FakeAPI
) -> None:
    result = runner.invoke(app, ["triggers", "stream", str(TRIGGER_ID), "--quiet"])

    assert result.exit_code == 0, result.output
    assert "attached" not in result.stderr
    assert len([line for line in result.stdout.splitlines() if line.strip()]) == 2


def test_trigger_stream_error_is_reported_not_hung(
    runner: CliRunner, fake_api: FakeAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_api.stream_error = CLIError(
        "EBS server failed with HTTP 502. the trigger's pipeline has no live service"
    )

    result = runner.invoke(app, ["triggers", "stream", str(TRIGGER_ID)])

    assert result.exit_code == 1
    assert "502" in result.stderr


def test_trigger_show_yaml_is_the_json_data_as_yaml(runner: CliRunner, fake_api: FakeAPI) -> None:
    as_json = runner.invoke(app, ["triggers", "show", str(TRIGGER_ID), "--json"])
    as_yaml = runner.invoke(app, ["triggers", "show", str(TRIGGER_ID), "--yaml"])
    assert as_json.exit_code == as_yaml.exit_code == 0
    assert yaml.safe_load(as_yaml.stdout) == json.loads(as_json.stdout)
    assert "enabled:" in as_yaml.stdout

    both = runner.invoke(app, ["triggers", "show", str(TRIGGER_ID), "--json", "--yaml"])
    assert both.exit_code == 1
    assert "--json or --yaml" in both.stderr


def test_project_selection_is_required_before_client_creation(runner: CliRunner, monkeypatch) -> None:
    monkeypatch.delenv("EBS_PROJECT")

    result = runner.invoke(app, ["triggers", "list"])

    assert result.exit_code == 2
    assert "Project" in result.stderr


def test_command_http_failure_is_nonzero_and_does_not_leak_token(
    runner: CliRunner, fake_api: FakeAPI
) -> None:
    from ebs_cli.errors import CLIError

    def fail(**kwargs):
        raise CLIError("EBS server returned HTTP 500. Retry later.")

    fake_api.list_triggers = fail

    result = runner.invoke(app, ["triggers", "list"])

    assert result.exit_code == 1
    assert "HTTP 500" in result.stderr
    assert "ebs_unit-test-token" not in result.output


def test_version_and_bare_help_succeed(runner: CliRunner) -> None:
    version = runner.invoke(app, ["--version"])
    bare = runner.invoke(app, [])

    assert version.exit_code == 0
    assert version.stdout.strip() == "0.1.1"
    assert bare.exit_code == 0
    assert "Usage:" in bare.stdout


def test_token_option_is_only_a_hidden_prompt_switch(runner: CliRunner) -> None:
    login_help = runner.invoke(app, ["auth", "login", "--help"], env={"COLUMNS": "200"})
    root_help = runner.invoke(app, ["--help"], env={"COLUMNS": "200"})

    assert login_help.exit_code == root_help.exit_code == 0
    plain_login_help = Text.from_ansi(login_help.stdout).plain
    plain_root_help = Text.from_ansi(root_help.stdout).plain
    assert "--token" in plain_login_help
    assert "hidden" in plain_login_help
    assert "--no-browser" in plain_login_help
    assert "--token" not in plain_root_help

    result = runner.invoke(app, ["auth", "login", "--token=ebs_not-an-allowed-value"])
    assert result.exit_code != 0
    assert "ebs_not-an-allowed-value" not in result.output
