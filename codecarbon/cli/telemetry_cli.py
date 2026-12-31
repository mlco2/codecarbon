"""CLI commands to configure CodeCarbon product telemetry tiers."""

import sys
from pathlib import Path
from typing import Optional

import questionary
import typer
from rich import print
from typing_extensions import Annotated

from codecarbon.cli.cli_utils import (
    create_new_config_file,
    get_config,
    overwrite_local_config,
)
from codecarbon.core.config import (
    _config_file_paths,
    get_hierarchical_config,
    get_hierarchical_config_with_sources,
    read_config_file,
)
from codecarbon.core.telemetry.schemas import TelemetryLevel
from codecarbon.core.telemetry.settings import (
    DEFAULT_TELEMETRY_LEVEL,
    TELEMETRY_LEVEL_CONFIG_KEY,
    TelemetrySettings,
    parse_telemetry_level,
)

telemetry_app = typer.Typer(
    help="Configure product telemetry (disabled or minimal).",
    no_args_is_help=False,
)

TIER_DESCRIPTIONS = {
    "disabled": "Nothing is sent.",
    "minimal": (
        "OS, Python/CodeCarbon versions, CPU/GPU model and count, RAM size, "
        "country/region, cloud provider. Sent once per process."
    ),
}


def normalize_telemetry_level(level: str) -> str:
    """Validate and normalize a telemetry tier string for CLI use.

    Args:
        level: User-provided tier name.

    Returns:
        Canonical tier value.

    Raises:
        typer.BadParameter: If the level is not a valid ``TelemetryLevel``.
    """
    try:
        return parse_telemetry_level(level).value
    except ValueError as error:
        raise typer.BadParameter(str(error)) from error


def pick_config_path_interactive() -> Path:
    """Prompt for which config file to update.

    Returns:
        Path chosen by the user.
    """
    global_path, local_path = (Path(p) for p in _config_file_paths())
    options = []
    if global_path.exists():
        options.append(str(global_path))
    if local_path.exists() and str(local_path) not in options:
        options.append(str(local_path))
    options.append("Create new config file")
    choice = questionary.select(
        "Which configuration file should store telemetry_level?",
        choices=options,
    ).ask()
    if choice is None:
        raise typer.Exit(0)
    if choice == "Create new config file":
        return create_new_config_file()
    return Path(choice).expanduser().resolve()


def write_telemetry_level(path: Path, level: str) -> None:
    """Persist ``telemetry_level`` to a config file.

    Args:
        path: Target ``.codecarbon.config`` path.
        level: Validated tier value.
    """
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("[codecarbon]\n", encoding="utf-8")
    overwrite_local_config("telemetry_level", level, path=path)


def warn_if_level_overridden(path: Path, level: str) -> None:
    """Warn when the level just written to ``path`` is not the one in effect.

    A local ``./.codecarbon.config`` overrides the global file, and
    ``CODECARBON_TELEMETRY_LEVEL`` overrides both, so saving an opt-out in the
    global file alone can leave telemetry on.

    Args:
        path: Config file ``level`` was written to.
        level: Validated tier value just written.
    """
    conf, sources = get_hierarchical_config_with_sources()
    resolved = TelemetrySettings.resolve(external_conf=conf).level.value
    if resolved == level:
        return
    source = sources.get(TELEMETRY_LEVEL_CONFIG_KEY)
    if source is None:
        reason = (
            f"{path} is not read by EmissionsTracker, which only reads "
            "~/.codecarbon.config, ./.codecarbon.config and CODECARBON_* variables"
        )
    else:
        reason = (
            f"{source} sets telemetry_level = "
            f"{conf[TELEMETRY_LEVEL_CONFIG_KEY]!r}, which takes precedence"
        )
    print(f"[yellow]Warning:[/yellow] telemetry is still {resolved!r} here: {reason}.")


def print_telemetry_status(config_path: Optional[Path] = None) -> None:
    """Print resolved telemetry settings.

    Without ``config_path``, uses the same merged file settings and env overlay
    as ``EmissionsTracker``. With ``config_path``, inspects that file only.

    Args:
        config_path: Optional single config file to inspect.
    """
    if config_path is not None:
        path = config_path.expanduser().resolve()
        if not path.exists():
            print(f"[yellow]Config file not found:[/yellow] {path}")
            print(f"Default tier: {DEFAULT_TELEMETRY_LEVEL.value} (not explicit)")
            return
        file_settings = get_config(path)
        external_conf = dict(file_settings)
        source_label = str(path)
    else:
        file_settings = {}
        for file_path in _config_file_paths():
            file_settings.update(read_config_file(file_path))
        external_conf = get_hierarchical_config()
        source_label = "merged ~/.codecarbon.config + ./.codecarbon.config"

    settings = TelemetrySettings.resolve(external_conf=external_conf)
    level = settings.level
    explicit = settings.is_explicit
    stored = file_settings.get("telemetry_level")
    print(f"Config source: {source_label}")
    print(f"telemetry_level in file(s): {stored!r}")
    print(f"Resolved tier: {level.value}")
    print(f"Explicitly configured: {explicit}")
    if level != TelemetryLevel.disabled:
        print(f"Sent once per process to {settings.api_url}/telemetry.")
    if not explicit:
        print("Opt out with: codecarbon telemetry set disabled")


def ask_telemetry_level_once() -> None:
    """Ask for a telemetry tier on first interactive CLI use, and remember it.

    Does nothing without a TTY (CI, SLURM, pipes) or once a tier is configured,
    so it never blocks an unattended run: the tracker's one-time notice covers
    those.
    """
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return
    if TelemetrySettings.resolve(external_conf=get_hierarchical_config()).is_explicit:
        return
    print("CodeCarbon product telemetry: which level do you want?")
    level = questionary.select(
        "telemetry_level:",
        choices=[
            questionary.Choice(f"{name} — {text}", name)
            for name, text in TIER_DESCRIPTIONS.items()
        ],
        default=DEFAULT_TELEMETRY_LEVEL.value,
    ).ask()
    if level is None:  # Ctrl-C: keep the default, ask again next time
        return
    path = Path(_config_file_paths()[0])
    write_telemetry_level(path, level)
    print(f"Saved telemetry_level = {level} in {path}")


def run_telemetry_interactive(config: Optional[Path] = None) -> None:
    """Run the interactive telemetry configuration wizard.

    Args:
        config: Optional fixed config path; otherwise prompt for file choice.
    """
    print("CodeCarbon product telemetry")
    print(
        "Separate from your dashboard experiment (codecarbon config). "
        "Controls optional, anonymous usage analytics.\n"
    )
    if config is None:
        path = pick_config_path_interactive()
    else:
        path = config.expanduser().resolve()

    choices = [
        questionary.Choice("disabled — " + TIER_DESCRIPTIONS["disabled"], "disabled"),
        questionary.Choice("minimal — " + TIER_DESCRIPTIONS["minimal"], "minimal"),
    ]
    try:
        current = get_config(path).get("telemetry_level")
    except FileNotFoundError:
        current = None
    valid_levels = {member.value for member in TelemetryLevel}
    default = current if current in valid_levels else "minimal"
    level = questionary.select(
        "Select telemetry_level:",
        choices=choices,
        default=default,
    ).ask()
    if level is None:
        raise typer.Exit(0)
    level = normalize_telemetry_level(level)
    write_telemetry_level(path, level)
    print(f"[green]Saved[/green] telemetry_level = {level} in {path}")
    warn_if_level_overridden(path, level)


@telemetry_app.callback(invoke_without_command=True)
def telemetry_entry(
    ctx: typer.Context,
    config: Annotated[
        Optional[Path],
        typer.Option(
            "--config",
            help="Path to .codecarbon.config (default: choose interactively).",
        ),
    ] = None,
) -> None:
    """Configure telemetry interactively when no subcommand is given."""
    if ctx.invoked_subcommand is None:
        run_telemetry_interactive(config=config)


@telemetry_app.command("status")
def status(
    config: Annotated[
        Optional[Path],
        typer.Option(
            "--config",
            help="Inspect one file only; default matches EmissionsTracker merge.",
        ),
    ] = None,
) -> None:
    """Print resolved telemetry tier and configuration source."""
    print_telemetry_status(config_path=config)


@telemetry_app.command("set")
def set_level(
    level: Annotated[
        str,
        typer.Argument(help="Telemetry tier: disabled or minimal."),
    ],
    config: Annotated[
        Optional[Path],
        typer.Option(
            "--config",
            help="Path to .codecarbon.config (default: ~/.codecarbon.config).",
        ),
    ] = None,
) -> None:
    """Write telemetry_level to a config file.

    Without ``--config``, this always writes the GLOBAL config file (creating
    it if missing), the same file ``ask_telemetry_level_once`` writes to: an
    opt-out must not depend on which local file happens to exist yet.
    """
    if config is not None:
        path = config.expanduser().resolve()
    else:
        path = Path(_config_file_paths()[0])
    normalized = normalize_telemetry_level(level)
    write_telemetry_level(path, normalized)
    print(f"[green]Saved[/green] telemetry_level = {normalized} in {path}")
    warn_if_level_overridden(path, normalized)
