"""Tests for codecarbon telemetry CLI commands."""

import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import typer
from typer.testing import CliRunner

from codecarbon.cli import main as cli_main
from codecarbon.cli.telemetry_cli import (
    normalize_telemetry_level,
    pick_config_path_interactive,
    telemetry_app,
    write_telemetry_level,
)


def test_normalize_telemetry_level_accepts_valid_values():
    assert normalize_telemetry_level("MINIMAL") == "minimal"
    assert normalize_telemetry_level("disabled") == "disabled"


def test_normalize_telemetry_level_rejects_invalid():
    with pytest.raises(typer.BadParameter):
        normalize_telemetry_level("bogus")


def test_telemetry_set_writes_config():
    runner = CliRunner()
    with tempfile.TemporaryDirectory() as tmp:
        config_path = Path(tmp) / ".codecarbon.config"
        result = runner.invoke(
            telemetry_app,
            ["set", "disabled", "--config", str(config_path)],
        )
        assert result.exit_code == 0
        assert "telemetry_level = disabled" in result.output
        content = config_path.read_text()
        assert "telemetry_level = disabled" in content


def test_telemetry_set_without_config_writes_global_not_local(tmp_path, monkeypatch):
    """Privacy: an opt-out without --config must land in the GLOBAL config,
    like ``ask_telemetry_level_once`` does, not in a newly created local one.
    """
    home = tmp_path / "home"
    home.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setattr(Path, "home", lambda: home)

    runner = CliRunner()
    result = runner.invoke(telemetry_app, ["set", "disabled"])
    assert result.exit_code == 0

    global_path = home / ".codecarbon.config"
    local_path = work / ".codecarbon.config"
    assert global_path.exists()
    assert "telemetry_level = disabled" in global_path.read_text()
    assert not local_path.exists()


@pytest.fixture
def home_and_work(tmp_path, monkeypatch):
    """Isolated $HOME and working directory, with no telemetry env var."""
    home = tmp_path / "home"
    home.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.delenv("CODECARBON_TELEMETRY_LEVEL", raising=False)
    return home, work


def test_telemetry_set_warns_when_local_config_overrides(home_and_work):
    """An opt-out saved in the global file must not report silent success
    when ./.codecarbon.config keeps telemetry on."""
    _, work = home_and_work
    local_path = work / ".codecarbon.config"
    local_path.write_text("[codecarbon]\ntelemetry_level = minimal\n")

    result = CliRunner().invoke(telemetry_app, ["set", "disabled"])

    assert result.exit_code == 0
    assert "Warning" in result.output
    assert "still 'minimal'" in result.output
    assert str(local_path) in result.output.replace("\n", "")


def test_telemetry_set_warns_when_env_var_overrides(home_and_work, monkeypatch):
    monkeypatch.setenv("CODECARBON_TELEMETRY_LEVEL", "minimal")

    result = CliRunner().invoke(telemetry_app, ["set", "disabled"])

    assert result.exit_code == 0
    assert "still 'minimal'" in result.output
    assert "CODECARBON_TELEMETRY_LEVEL" in result.output


def test_telemetry_set_warns_when_config_file_is_not_read(home_and_work, tmp_path):
    other = tmp_path / "elsewhere.config"

    result = CliRunner().invoke(
        telemetry_app, ["set", "disabled", "--config", str(other)]
    )

    assert result.exit_code == 0
    assert "still 'minimal'" in result.output
    assert "is not read" in result.output


def test_telemetry_set_no_warning_when_level_takes_effect(home_and_work):
    result = CliRunner().invoke(telemetry_app, ["set", "disabled"])

    assert result.exit_code == 0
    assert "Warning" not in result.output


def test_telemetry_interactive_warns_when_overridden(home_and_work, monkeypatch):
    home, _ = home_and_work
    monkeypatch.setenv("CODECARBON_TELEMETRY_LEVEL", "minimal")
    with patch("codecarbon.cli.telemetry_cli.questionary.select") as select:
        select.return_value.ask.return_value = "disabled"
        result = CliRunner().invoke(
            telemetry_app, ["--config", str(home / ".codecarbon.config")]
        )

    assert result.exit_code == 0
    assert "CODECARBON_TELEMETRY_LEVEL" in result.output


def test_telemetry_status_reports_stored_level():
    runner = CliRunner()
    with tempfile.TemporaryDirectory() as tmp:
        config_path = Path(tmp) / ".codecarbon.config"
        config_path.write_text("[codecarbon]\ntelemetry_level = minimal\n")
        result = runner.invoke(
            telemetry_app,
            ["status", "--config", str(config_path)],
        )
        assert result.exit_code == 0
        assert "Resolved tier: minimal" in result.output
        assert "Explicitly configured: True" in result.output


def test_telemetry_status_merged_matches_tracker_precedence():
    runner = CliRunner()
    with tempfile.TemporaryDirectory() as tmp:
        global_path = Path(tmp) / "global.config"
        local_path = Path(tmp) / "local.config"
        global_path.write_text("[codecarbon]\ntelemetry_level = minimal\n")
        local_path.write_text("[codecarbon]\ntelemetry_level = disabled\n")
        paths = (str(global_path), str(local_path))
        with (
            patch("codecarbon.core.config._config_file_paths", return_value=paths),
            patch(
                "codecarbon.cli.telemetry_cli._config_file_paths", return_value=paths
            ),
        ):
            result = runner.invoke(telemetry_app, ["status"])
        assert result.exit_code == 0
        assert "telemetry_level in file(s): 'disabled'" in result.output
        assert "Resolved tier: disabled" in result.output
        assert "merged" in result.output


def test_telemetry_status_env_level_is_not_reported_as_stored(tmp_path, monkeypatch):
    local_path = tmp_path / "local.config"
    local_path.write_text("[codecarbon]\ntelemetry_level = minimal\n")
    monkeypatch.setenv("CODECARBON_TELEMETRY_LEVEL", "disabled")
    paths = (str(tmp_path / "missing.config"), str(local_path))
    with (
        patch("codecarbon.core.config._config_file_paths", return_value=paths),
        patch("codecarbon.cli.telemetry_cli._config_file_paths", return_value=paths),
    ):
        result = CliRunner().invoke(telemetry_app, ["status"])
    assert result.exit_code == 0
    assert "telemetry_level in file(s): 'minimal'" in result.output
    assert "Resolved tier: disabled" in result.output


def test_monitor_passes_telemetry_level_override(monkeypatch):
    captured = {}

    class FakeTracker:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self._conf = {"output_file": "emissions.csv"}

        def start(self):
            return None

        def stop(self):
            return 0.0

    monkeypatch.setattr("codecarbon.emissions_tracker.EmissionsTracker", FakeTracker)

    runner = CliRunner()
    result = runner.invoke(
        cli_main.codecarbon,
        [
            "monitor",
            "--no-api",
            "--telemetry-level",
            "disabled",
            "--",
            "echo",
            "ok",
        ],
    )
    assert result.exit_code == 0
    assert captured.get("telemetry_level") == "disabled"


def test_monitor_rejects_invalid_telemetry_level():
    runner = CliRunner()
    result = runner.invoke(
        cli_main.codecarbon,
        ["monitor", "--telemetry-level", "invalid"],
    )
    assert result.exit_code != 0


def test_telemetry_status_missing_config_file():
    runner = CliRunner()
    with tempfile.TemporaryDirectory() as tmp:
        missing = Path(tmp) / "missing.config"
        result = runner.invoke(
            telemetry_app,
            ["status", "--config", str(missing)],
        )
    assert result.exit_code == 0
    assert "Config file not found" in result.output
    assert "not explicit" in result.output


def test_telemetry_status_shows_implicit_warning():
    runner = CliRunner()
    with (
        patch("codecarbon.cli.telemetry_cli._config_file_paths", return_value=()),
        patch("codecarbon.cli.telemetry_cli.get_hierarchical_config", return_value={}),
    ):
        result = runner.invoke(telemetry_app, ["status"])
    assert "Explicitly configured: False" in result.output
    assert "Sent once per process to" in result.output


def test_write_telemetry_level_creates_missing_file(tmp_path):
    config_path = tmp_path / "nested" / ".codecarbon.config"
    write_telemetry_level(config_path, "minimal")
    assert config_path.exists()
    assert "telemetry_level = minimal" in config_path.read_text()


def test_pick_config_path_interactive_create_new():
    with patch("codecarbon.cli.telemetry_cli.questionary.select") as mock_select:
        mock_select.return_value.ask.return_value = "Create new config file"
        with patch(
            "codecarbon.cli.telemetry_cli.create_new_config_file",
            return_value=Path("/tmp/new.config"),
        ) as mock_create:
            path = pick_config_path_interactive()
    mock_create.assert_called_once()
    assert path == Path("/tmp/new.config")


def test_pick_config_path_lists_existing_configs(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    global_path = home / ".codecarbon.config"
    global_path.write_text("[codecarbon]\n", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    local_path = work / ".codecarbon.config"
    local_path.write_text("[codecarbon]\n", encoding="utf-8")
    monkeypatch.chdir(work)
    monkeypatch.setattr(Path, "home", lambda: home)
    with patch("codecarbon.cli.telemetry_cli.questionary.select") as mock_select:
        mock_select.return_value.ask.return_value = str(local_path)
        path = pick_config_path_interactive()
    assert path == local_path.resolve()


def test_pick_config_path_lists_same_file_once(tmp_path, monkeypatch):
    """Run from $HOME, the global and local config are the same file."""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".codecarbon.config").write_text("[codecarbon]\n", encoding="utf-8")
    monkeypatch.chdir(home)
    monkeypatch.setattr(Path, "home", lambda: home)
    with patch("codecarbon.cli.telemetry_cli.questionary.select") as mock_select:
        mock_select.return_value.ask.return_value = "Create new config file"
        with patch("codecarbon.cli.telemetry_cli.create_new_config_file"):
            pick_config_path_interactive()
    choices = mock_select.call_args.kwargs["choices"]
    assert choices == [
        str((home / ".codecarbon.config").resolve()),
        "Create new config file",
    ]


def test_pick_config_path_interactive_cancel_exits():
    """Ctrl-C at the prompt makes questionary return None."""
    with patch("codecarbon.cli.telemetry_cli.questionary.select") as mock_select:
        mock_select.return_value.ask.return_value = None
        with pytest.raises(typer.Exit):
            pick_config_path_interactive()


def test_telemetry_default_command_runs_interactive_wizard(tmp_path):
    config_path = tmp_path / ".codecarbon.config"
    config_path.write_text("[codecarbon]\n", encoding="utf-8")
    runner = CliRunner()
    with patch("codecarbon.cli.telemetry_cli.questionary.select") as mock_select:
        mock_select.return_value.ask.return_value = "disabled"
        result = runner.invoke(telemetry_app, ["--config", str(config_path)])
    assert result.exit_code == 0
    assert "telemetry_level = disabled" in config_path.read_text()


def test_telemetry_interactive_exits_when_selection_cancelled(tmp_path):
    config_path = tmp_path / ".codecarbon.config"
    config_path.write_text("[codecarbon]\n", encoding="utf-8")
    runner = CliRunner()
    with patch("codecarbon.cli.telemetry_cli.questionary.select") as mock_select:
        mock_select.return_value.ask.return_value = None
        result = runner.invoke(telemetry_app, ["--config", str(config_path)])
    assert result.exit_code == 0
    assert "telemetry_level" not in config_path.read_text()


def test_telemetry_interactive_prompts_for_config_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    select = MagicMock()
    select.ask.return_value = "minimal"
    with patch(
        "codecarbon.cli.telemetry_cli.pick_config_path_interactive",
        return_value=tmp_path / ".codecarbon.config",
    ):
        with patch(
            "codecarbon.cli.telemetry_cli.questionary.select", return_value=select
        ):
            result = runner.invoke(telemetry_app, [])
    config_path = tmp_path / ".codecarbon.config"
    assert result.exit_code == 0
    assert config_path.exists()
    assert "telemetry_level = minimal" in config_path.read_text()


def test_ask_telemetry_level_once_never_prompts_without_tty():
    from codecarbon.cli.telemetry_cli import ask_telemetry_level_once

    with (
        patch("codecarbon.cli.telemetry_cli.sys") as mock_sys,
        patch("codecarbon.cli.telemetry_cli.questionary.select") as mock_select,
    ):
        mock_sys.stdin.isatty.return_value = False
        ask_telemetry_level_once()
    mock_select.assert_not_called()


def test_ask_telemetry_level_once_stores_answer_in_global_config(tmp_path):
    from codecarbon.cli.telemetry_cli import ask_telemetry_level_once

    global_path = tmp_path / ".codecarbon.config"
    with (
        patch("codecarbon.cli.telemetry_cli.sys") as mock_sys,
        patch("codecarbon.cli.telemetry_cli.get_hierarchical_config", return_value={}),
        patch(
            "codecarbon.cli.telemetry_cli._config_file_paths",
            return_value=(str(global_path), str(tmp_path / "local")),
        ),
        patch("codecarbon.cli.telemetry_cli.questionary.select") as mock_select,
    ):
        mock_sys.stdin.isatty.return_value = True
        mock_sys.stdout.isatty.return_value = True
        mock_select.return_value.ask.return_value = "disabled"
        ask_telemetry_level_once()
    assert "telemetry_level = disabled" in global_path.read_text()


@pytest.mark.parametrize(
    ("conf", "answer"),
    [({"telemetry_level": "minimal"}, "disabled"), ({}, None)],
    ids=["already-explicit", "ctrl-c"],
)
def test_ask_telemetry_level_once_writes_nothing(tmp_path, conf, answer):
    from codecarbon.cli.telemetry_cli import ask_telemetry_level_once

    global_path = tmp_path / ".codecarbon.config"
    with (
        patch("codecarbon.cli.telemetry_cli.sys") as mock_sys,
        patch(
            "codecarbon.cli.telemetry_cli.get_hierarchical_config", return_value=conf
        ),
        patch(
            "codecarbon.cli.telemetry_cli._config_file_paths",
            return_value=(str(global_path), str(tmp_path / "local")),
        ),
        patch("codecarbon.cli.telemetry_cli.questionary.select") as mock_select,
    ):
        mock_sys.stdin.isatty.return_value = True
        mock_sys.stdout.isatty.return_value = True
        mock_select.return_value.ask.return_value = answer
        ask_telemetry_level_once()
    assert not global_path.exists()


class _UnreachableApi:
    """Stops the config wizard at its first API call."""

    def __init__(self, *args, **kwargs):
        pass

    def set_access_token(self, token):
        pass

    def get_list_organizations(self):
        raise RuntimeError("no API in tests")


@pytest.fixture
def config_wizard(home_and_work, monkeypatch):
    """Run `codecarbon config` with no API; the telemetry prompt answers
    `disabled` into the global file, like ask_telemetry_level_once does."""
    home, _ = home_and_work
    monkeypatch.setattr("codecarbon.cli.auth.get_access_token", lambda: "token")
    monkeypatch.setattr("codecarbon.core.api_client.ApiClient", _UnreachableApi)
    asked = []

    def fake_ask():
        asked.append(True)
        write_telemetry_level(home / ".codecarbon.config", "disabled")

    monkeypatch.setattr(cli_main, "ask_telemetry_level_once", fake_ask)
    return home, asked


def test_config_first_run_keeps_telemetry_answer(config_wizard):
    """On a first run the telemetry answer must not make the wizard see an
    'existing' global config, nor be erased when it creates that file."""
    home, asked = config_wizard

    # Accept the default config path, then the default API endpoint.
    result = CliRunner().invoke(cli_main.codecarbon, ["config"], input="\n\n")

    assert asked == [True]
    assert "Existing global config file found" not in result.output
    content = (home / ".codecarbon.config").read_text()
    assert "telemetry_level = disabled" in content
    assert "api_endpoint" in content


def test_config_keeping_existing_file_still_asks_telemetry(config_wizard):
    home, asked = config_wizard
    (home / ".codecarbon.config").write_text("[codecarbon]\n")

    with (
        patch.object(cli_main, "show_config"),
        patch.object(
            cli_main, "questionary_prompt", return_value="~/.codecarbon.config"
        ),
    ):
        result = CliRunner().invoke(cli_main.codecarbon, ["config"], input="n\n")

    assert result.exit_code == 0
    assert "Using already existing global config file" in result.output
    assert asked == [True]
