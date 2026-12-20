"""CLI argument parsing and entry point."""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import re
import signal
import sys
from pathlib import Path

import aiohttp
from aiohttp import web

from src import __version__
from src.color_formatter import ColorFormatter
from src.config import load_config
from src.swapper import Swapper
from src.variant_state import VariantStateStore, state_path

logger = logging.getLogger(__name__)

SERVER_SHUTDOWN_TIMEOUT = 2.0


_DURATION_RE = re.compile(r"^([0-9]+)([smh]?)$")
_DURATION_MULTIPLIERS = {"": 1, "s": 1, "m": 60, "h": 3600}


def parse_duration(value: str) -> int:
    """Parse a CLI duration into seconds.

    Accepts bare integer seconds or integer s/m/h suffixes.
    """
    match = _DURATION_RE.fullmatch(value)
    if not match:
        raise argparse.ArgumentTypeError(
            "duration must be a non-negative integer with optional "
            "s, m, or h suffix"
        )
    amount, unit = match.groups()
    return int(amount) * _DURATION_MULTIPLIERS[unit]


def parse_non_negative_seconds(value: str) -> float:
    """Parse a non-negative number of seconds (fractions allowed)."""
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "must be a non-negative number of seconds"
        ) from None
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError(
            "must be a non-negative number of seconds"
        )
    return seconds


def parse_positive_seconds(value: str) -> float:
    """Parse a positive number of seconds (fractions allowed)."""
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "must be a positive number of seconds"
        ) from None
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError(
            "must be a positive number of seconds"
        )
    return seconds


HELP_DESCRIPTION = """\
Reverse proxy that starts, stops, and routes to local AI model servers.

Each request goes to the model named in its "model" field. The models
and their launch commands come from a YAML config file. A model that
has had no traffic for --idle-timeout is stopped to free VRAM. The
browser control panel is at /control and statistics are at /stats.

Once the switcher is listening, SIGHUP reloads the config file without
a restart; SIGINT or SIGTERM stops every running model and exits.
"""

HELP_EPILOG = """\
examples:
  Start with the default address (127.0.0.1:8080):
    model-switcher --config config.yaml

  Listen on all interfaces, port 9000:
    model-switcher --config config.yaml --host 0.0.0.0 --port 9000

  Let requests replace the running model; a newer request also
  replaces a model that is still loading:
    model-switcher --config config.yaml --automatic-switch --quick-switch

  Run several models at once; stop each after 1 hour without traffic:
    model-switcher --config config.yaml --multi-engine --idle-timeout 1h

  Never unload an idle model:
    model-switcher --config config.yaml --idle-timeout 0

  Allow slow loads (300 s) and send SSE keepalives every 10 s:
    model-switcher --config config.yaml --timeout 300 --sse-keepalive 10

  Add timestamps to log lines:
    model-switcher --config config.yaml --timestamp

exit status:
  0 on normal shutdown, 1 on an error, such as a bad config file,
  2 on a usage error.

see also:
  docs/CLI.md (flags, timeouts, keepalives), docs/CONFIGURATION.md
  (config file), docs/CONTROL.md (switching, control panel, API)
"""


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        prog="model-switcher",
        description=HELP_DESCRIPTION,
        epilog=HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    listener = parser.add_argument_group("config and listener")
    listener.add_argument(
        "--config",
        required=True,
        metavar="FILE",
        help="Path to YAML config file (required)",
    )
    listener.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind address (default: 127.0.0.1)",
    )
    listener.add_argument(
        "--port",
        type=int,
        default=8080,
        help="Listen port (default: 8080)",
    )

    switching = parser.add_argument_group("model switching")
    switching.add_argument(
        "--automatic-switch",
        action="store_true",
        default=False,
        help=(
            "Let a request for another model replace the running model "
            "(default: off; a request still loads its model when none is "
            "running)"
        ),
    )
    switching.add_argument(
        "--quick-switch",
        action="store_true",
        default=False,
        help=(
            "Let a different-model request supersede a model that is still "
            "loading (default: off)"
        ),
    )
    switching.add_argument(
        "--multi-engine",
        action="store_true",
        default=False,
        help=(
            "Run several models at once, one engine per model; each "
            "request goes to its model's engine. Start and stop engines on "
            "/control or with the control API; a request starts its model "
            "only while no engine runs. Cannot be combined with "
            "--automatic-switch or --quick-switch (default: off)"
        ),
    )
    switching.add_argument(
        "--idle-timeout",
        type=parse_duration,
        default=parse_duration("30m"),
        metavar="DURATION",
        help="Unload idle model after duration (default: 30m; 0 disables)",
    )

    timeouts = parser.add_argument_group("timeouts and connections")
    timeouts.add_argument(
        "--timeout",
        type=int,
        default=60,
        help=(
            "For positive values: total swap/non-stream timeout and "
            "stream connection/read-inactivity timeout in seconds; "
            "streams have no total timeout (default: 60)"
        ),
    )
    timeouts.add_argument(
        "--sse-keepalive",
        type=parse_non_negative_seconds,
        default=15.0,
        metavar="SECONDS",
        help=(
            "Send an SSE keepalive comment to the client after this many "
            "seconds without stream data (default: 15; 0 disables)"
        ),
    )
    timeouts.add_argument(
        "--upstream-keepalive",
        type=parse_positive_seconds,
        default=4.0,
        metavar="SECONDS",
        help=(
            "Close a pooled upstream connection after this many idle "
            "seconds; keep it below the upstream's own keep-alive limit "
            "(default: 4)"
        ),
    )

    logging_group = parser.add_argument_group("logging")
    logging_group.add_argument(
        "--timestamp",
        action="store_true",
        default=False,
        help="Include timestamps in log output",
    )
    args = parser.parse_args(argv)
    if args.multi_engine and (args.automatic_switch or args.quick_switch):
        parser.error(
            "--multi-engine cannot be combined with --automatic-switch "
            "or --quick-switch"
        )
    return args


async def _run_server(
    host: str,
    port: int,
    swapper: Swapper,
    shutdown_event: asyncio.Event,
) -> None:
    """Run the aiohttp server."""
    app = web.Application(client_max_size=100 * 1024**2)
    app.router.add_route("*", "/{path:.*}", swapper.handle_request)

    runner = web.AppRunner(app, shutdown_timeout=SERVER_SHUTDOWN_TIMEOUT)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()

    logger.info("Listening on %s:%d", host, port)
    logger.info(
        "Available models: %s",
        ", ".join(swapper.config.public_names()),
    )
    if getattr(swapper, "multi_engine", False):
        logger.info("Multi-engine mode: several models can run at once")

    await shutdown_event.wait()

    await runner.cleanup()
    logger.info("Server stopped")


def reload_on_sighup(swapper: Swapper) -> None:
    """Reload the config for SIGHUP, exactly like the control API does.

    Logs the summary (info) or the reason it did not reload (warning).
    A busy or shutting-down switcher is skipped without a retry. This
    never raises and never stops the switcher.
    """
    try:
        kind, detail = swapper.control_reload_config()
    except Exception:
        logger.exception("SIGHUP: config reload crashed; old config kept")
        return
    if kind == "success":
        running_models = detail.get("running_changed_models")
        if not detail["running_changed"]:
            running = ""
        elif running_models:
            # Multi-engine mode names the engines that keep old settings.
            running = (
                "; old settings kept until stopped for running "
                f"{', '.join(running_models)}"
            )
        else:
            running = (
                "; the running model keeps its old settings until it stops"
            )
        logger.info(
            "SIGHUP: config reloaded (added %d, removed %d, changed %d%s)",
            len(detail["added"]),
            len(detail["removed"]),
            len(detail["changed"]),
            running,
        )
    elif kind == "config_invalid":
        logger.warning("SIGHUP: config not reloaded: %s", detail)
    elif kind == "control_busy":
        logger.warning(
            "SIGHUP: reload skipped because a model is loading or "
            "unloading; send SIGHUP again when it is done"
        )
    elif kind == "shutting_down":
        logger.info("SIGHUP: reload skipped, the switcher is shutting down")
    else:
        logger.warning("SIGHUP: reload skipped (%s)", kind)


async def _main(argv: list[str] | None = None) -> None:
    """Async main entry point."""
    args = parse_args(argv)

    # Setup logging
    handler = logging.StreamHandler()
    handler.setFormatter(
        ColorFormatter(
            "%(asctime)s [%(levelname)s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
            show_timestamp=args.timestamp,
        )
    )
    logging.basicConfig(level=logging.INFO, handlers=[handler])

    # Load config
    try:
        config = load_config(args.config)
    except (FileNotFoundError, ValueError) as exc:
        logger.error("Config error: %s", exc)
        sys.exit(1)

    logger.info(
        "Loaded %d model(s): %s",
        len(config.models),
        list(config.models.keys()),
    )

    # Start each variant model on its last picked variant unless the YAML
    # changed since (src/variant_state.py).
    config_path = Path(args.config).resolve()
    variant_state = VariantStateStore(state_path(config_path))
    variant_state.restore(config)

    # Create shared client session for upstream requests
    # Pooled connections idle for --upstream-keepalive seconds are closed
    # before the upstream closes them (vLLM/uvicorn: 5 s).
    client_timeout = aiohttp.ClientTimeout(total=args.timeout)
    connector = aiohttp.TCPConnector(
        keepalive_timeout=args.upstream_keepalive,
    )
    client = aiohttp.ClientSession(timeout=client_timeout, connector=connector)

    # Create swapper (multi-engine mode only when asked for).
    mode = {"multi_engine": True} if args.multi_engine else {}
    swapper = Swapper(
        config,
        timeout=args.timeout,
        idle_timeout=args.idle_timeout,
        quick_switch=args.quick_switch,
        automatic_switch=args.automatic_switch,
        sse_keepalive=args.sse_keepalive,
        client=client,
        **mode,
    )
    # Kept for control API config reload (absolute, so a later chdir
    # cannot change which file is read).
    swapper.config_path = config_path
    swapper.variant_state = variant_state

    # Shutdown coordination
    shutdown_event = asyncio.Event()
    main_task = asyncio.current_task()
    shutdown_requested = False

    def _signal_handler() -> None:
        nonlocal shutdown_requested
        if shutdown_requested:
            logger.info("Shutdown signal received again; forcing shutdown")
            if main_task is not None:
                main_task.cancel()
            return

        logger.info("Shutdown signal received")
        shutdown_requested = True
        shutdown_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _signal_handler)
        except NotImplementedError:
            pass

    def _sighup_handler() -> None:
        if shutdown_requested:
            logger.info("SIGHUP: reload skipped, shutdown in progress")
            return
        reload_on_sighup(swapper)

    # SIGHUP reloads the config (like POST /api/v1/control/reload) and
    # never stops the switcher. Not available on every platform.
    sighup = getattr(signal, "SIGHUP", None)
    if sighup is not None:
        try:
            loop.add_signal_handler(sighup, _sighup_handler)
        except NotImplementedError:
            pass

    try:
        await _run_server(args.host, args.port, swapper, shutdown_event)
    finally:
        await swapper.shutdown()


def main() -> None:
    """Sync entry point for console script."""
    try:
        asyncio.run(_main())
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass


if __name__ == "__main__":
    main()
