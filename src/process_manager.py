"""Upstream process lifecycle management."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shlex
import signal
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

GRACE_PERIOD = 3  # seconds to wait after SIGTERM before SIGKILL


class ProcessStopError(RuntimeError):
    """Raised when a tracked process cannot be confirmed stopped."""


_NINFER_LEVEL_RE = re.compile(
    r"^\s*\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}\]\s+"
    r"\[(?P<level>INFO|WARNING|ERROR)\]\s+ninfer-serve:",
    re.IGNORECASE,
)

# TabbyAPI (loguru via rich): optional "HH:MM:SS.mmm " time of day, then an
# uppercase loguru level name directly followed by a colon.
_TABBY_LEVEL_RE = re.compile(
    r"^\s*(?:\d{2}:\d{2}:\d{2}\.\d{3}\s+)?"
    r"(?P<level>TRACE|DEBUG|INFO|SUCCESS|WARNING|ERROR|CRITICAL):(?:\s|$)"
)

# Strata (serve/server.py) prints plain lines starting "[strata] " with no
# level field; warnings say "WARNING: ...". Only upper-case level words count.
_STRATA_PREFIX = "[strata] "
_STRATA_ERROR_RE = re.compile(r"\b(?:ERROR|FATAL|CRITICAL)\b")
_STRATA_WARNING_RE = re.compile(r"\b(?:WARNING|WARN)\b")

# TensorFold prints plain lines starting "[tensorfold] " with no level field;
# severity is the first word(s) of the message: "warning:" / "WARNING:",
# "request error: ..." (traceback follows on stderr without the prefix),
# "stream error: ...".
_TENSORFOLD_PREFIX = "[tensorfold] "
_TENSORFOLD_ERROR_RE = re.compile(r"(?:request |stream )?error:", re.IGNORECASE)
_TENSORFOLD_WARNING_RE = re.compile(r"warning:", re.IGNORECASE)

# Splash (server/diagnostics.py print_status, runtime StderrLine.hpp logLine)
# prints "HH:MM:SS <event> · <details>" ("--:--:--" when the runtime has no
# local time); severity is the event. Other events fall through to the rules
# below, which leave them info. Native "error: ..." exit lines (runtime
# main.mm) already match the generic rule.
_SPLASH_EVENT_RE = re.compile(
    r"^(?:\d{2}:\d{2}:\d{2}|--:--:--) (?P<event>[^\u00b7]+?) \u00b7(?: |$)"
)
_SPLASH_EVENT_LEVELS = {
    "Error": logging.ERROR,
    "Engine failed": logging.ERROR,
    "Engine restart failed": logging.ERROR,
    "Engine stopped": logging.ERROR,
    "Warning": logging.WARNING,
    "Refused": logging.WARNING,
}

# Basalt (serve/*.py) prints lines starting "[server] "; severity is the
# label right after the prefix: "error:" / "warning:" (literal) or the
# padded "warning  " that serve/util/console.py tagged() writes. Other
# "[server]" lines (tagged labels such as "ready", "weights", plain text)
# are info.
_BASALT_PREFIX = "[server] "
_BASALT_LABEL_RE = re.compile(r"(?P<label>error|warning)(?::| {2,})")
_BASALT_LABEL_LEVELS = {"error": logging.ERROR, "warning": logging.WARNING}

# Sushi (beamivalice/sushi v2.0.0, src/*.zig) prints lines with no level
# field and no common prefix. These are the exact texts of some of its
# log.err / log.warn calls, checked against its log.info texts. They apply
# only to lines no rule above or below matches; unlisted lines stay info.
# A bare "  -> <ErrorName>" counts only when the name is a compound one such
# as OutOfMemory: one plain word ("  -> Done") could be ordinary text, so
# single-word error names stay info.
_SUSHI_ERROR_RE = re.compile(
    r"\[scheduler\] (?:model load failed: "
    r"|(?:batched )?decode aborted: MLX failure "
    r"|finish suppressed: the last forward failed \()"
    r"|\[registry\] load failed for model id="
    r"|\[load\] .+ is not loaded: "
    r"|\[load\] .+: unsupported model format\. Serve a safetensors checkpoint"
    r"|cannot read the model at .+: "
    r"|failed to load tokenizer from .+ \(incomplete download\? `sushi pull`"
    r"|--alias '.*': conflicts with another discovered model of the same id$"
    r"|\[slot\] request \d+ failed \(\w+\): "
    r"|  -> (?:streaming )?error: \S"
    r"|  -> (?=\w*[a-z])[A-Z][A-Za-z0-9]*[A-Z][A-Za-z0-9]*$"  # compound name
    r"|\[(?:scheduler|batched|mtp|hosted)\](?: a [a-z' -]+)?"
    r" decode tick failed: \w"
    r"|Refusing to load \S.*: \S"
    r"|(?:poll|accept) error: (?:error\.)?\w+(?: \(no census: \w+\))?$"
    r"|(?:conn thread args alloc|spawn conn thread) failed: (?:error\.)?\w+$"
)
_SUSHI_WARNING_RE = re.compile(
    r"\[http\] (?:413: |431: |connection cap reached \(\d+\): "
    r"|a connection's writes stay unbounded: )"
    r"|[A-Z]+ /\S* -> (?:4\d\d|500) \("  # "<METHOD> <path> -> 400 (why)"
    r"|  -> 500 \(.+\) while resolving model$"
    r"|shutdown: \d+ connection thread\(s\) and .+ still active after \d+ms"
)

_UPSTREAM_LEVEL_RE = re.compile(
    r"^\s*(?:"
    r"(?:\d+\.)+\d+\s+"  # llama.cpp: dotted timestamp (13.31.779.183)
    r"|"
    r"(?:\(\s*\w[\w\s=()]*\)\s+)"  # vLLM: (Component pid=X)
    r")?"
    r"(?P<level>I|W|E|F|INFO|WARN|WARNING|ERROR|FATAL|CRITICAL)\b",
    re.IGNORECASE,
)


@dataclass
class ProcessHandle:
    """Wrapper around a running upstream process."""

    model_name: str
    port: int
    process: asyncio.subprocess.Process
    process_group_id: int | None = None
    stopped: bool = False
    _stdout_task: asyncio.Task | None = None
    _stderr_task: asyncio.Task | None = None
    shutdown_cmd: str | None = field(default=None, repr=False)
    shutdown_timeout: float = 30
    # Seconds between SIGTERM and SIGKILL; None means GRACE_PERIOD.
    stop_grace: float | None = None
    # Idle seconds before unload (0 = never); None means the shared timeout.
    idle_timeout: float | None = None
    hook_succeeded: bool = False
    hook_process: ProcessHandle | None = field(default=None, repr=False)
    hook_exit_ok: bool = False
    local_cleanup_done: bool = False
    cleanup_committed: bool = False
    cleanup_task: asyncio.Task | None = field(default=None, repr=False)


async def _drain_stream(
    reader: asyncio.StreamReader, prefix: str | None = None
) -> None:
    """Read lines from a stream and log them as upstream output."""
    try:
        while True:
            line = await reader.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").rstrip("\n\r")
            if text:
                _log_upstream_line(text, prefix)
    except asyncio.CancelledError:
        pass


def _log_upstream_line(text: str, prefix: str | None = None) -> None:
    """Log an upstream output line at the level indicated by the line.

    ``prefix`` (multi-engine mode: the model id) is logged as
    ``[prefix] line``; the level still comes from the original line.
    """
    level = _upstream_log_level(text)
    if prefix is not None:
        text = f"[{prefix}] {text}"
    if level == logging.INFO:
        logger.log(level, text, extra={"plain_upstream": True})
        return
    logger.log(level, text)


def _upstream_log_level(text: str) -> int:
    """Infer an upstream log level from common severity markers."""
    if text.startswith(_STRATA_PREFIX):
        return _strata_log_level(text)
    if text.startswith(_TENSORFOLD_PREFIX):
        return _tensorfold_log_level(text[len(_TENSORFOLD_PREFIX):])
    if text.startswith(_BASALT_PREFIX):
        return _basalt_log_level(text[len(_BASALT_PREFIX):])
    splash = _SPLASH_EVENT_RE.match(text)
    if splash and splash.group("event") in _SPLASH_EVENT_LEVELS:
        return _SPLASH_EVENT_LEVELS[splash.group("event")]
    match = (
        _NINFER_LEVEL_RE.search(text)
        or _TABBY_LEVEL_RE.search(text)
        or _UPSTREAM_LEVEL_RE.search(text)
    )
    if not match:
        return _sushi_log_level(text)

    marker = match.group("level").upper()
    if marker in {"W", "WARN", "WARNING"}:
        return logging.WARNING
    if marker in {"E", "F", "ERROR", "FATAL", "CRITICAL"}:
        return logging.ERROR
    return logging.INFO


def _strata_log_level(text: str) -> int:
    """Level for a Strata ``[strata] ...`` line from upper-case level words."""
    if _STRATA_ERROR_RE.search(text):
        return logging.ERROR
    if _STRATA_WARNING_RE.search(text):
        return logging.WARNING
    return logging.INFO


def _tensorfold_log_level(message: str) -> int:
    """Level for the message after ``[tensorfold] `` from its leading word."""
    if _TENSORFOLD_ERROR_RE.match(message):
        return logging.ERROR
    if _TENSORFOLD_WARNING_RE.match(message):
        return logging.WARNING
    return logging.INFO


def _basalt_log_level(message: str) -> int:
    """Level for the message after ``[server] `` from its leading label."""
    label = _BASALT_LABEL_RE.match(message)
    if label:
        return _BASALT_LABEL_LEVELS[label.group("label")]
    return logging.INFO


def _sushi_log_level(text: str) -> int:
    """Level for a known Sushi error or warning line, else info."""
    if _SUSHI_ERROR_RE.match(text):
        return logging.ERROR
    if _SUSHI_WARNING_RE.match(text):
        return logging.WARNING
    return logging.INFO


async def start_process(
    model_name: str, cmd: str, port: int, *, log_prefix: str | None = None
) -> ProcessHandle:
    """Start an upstream process and pipe its output.

    Args:
        model_name: Human-readable model identifier for lifecycle logs.
        cmd: Shell command to execute.
        port: Port the process should listen on.
        log_prefix: When set, each output line is logged as
            ``[log_prefix] line`` (multi-engine mode).

    Returns:
        ProcessHandle wrapping the running process.

    Raises:
        subprocess.SubprocessError: if the process fails to start.
    """
    args = shlex.split(cmd)

    logger.info("Starting %s on port %d: %s", model_name, port, cmd)

    start_kwargs = {}
    if os.name == "posix":
        start_kwargs["start_new_session"] = True

    process = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **start_kwargs,
    )

    stdout_task = asyncio.create_task(
        _drain_stream(process.stdout, log_prefix),
        name=f"stdout-{model_name}",
    )
    stderr_task = asyncio.create_task(
        _drain_stream(process.stderr, log_prefix),
        name=f"stderr-{model_name}",
    )

    handle = ProcessHandle(
        model_name=model_name,
        port=port,
        process=process,
        process_group_id=process.pid if os.name == "posix" else None,
        _stdout_task=stdout_task,
        _stderr_task=stderr_task,
    )
    return handle


async def stop_process(handle: ProcessHandle) -> None:
    """Stop a running upstream process.

    Sends SIGTERM to the process group, waits up to ``handle.stop_grace``
    seconds (GRACE_PERIOD when unset), then SIGKILLs the group. Falls back
    to direct process signals if group signaling is unavailable.
    """
    proc = handle.process
    pid = proc.pid
    grace = GRACE_PERIOD if handle.stop_grace is None else handle.stop_grace

    signal_error: Exception | None = None
    terminated = False

    try:
        # Keep the initial liveness probe inside the same normalization and
        # log-task finalization boundary as signaling and wait failures.
        parent_already_exited = proc.returncode is not None
        group_exists = _process_group_exists(handle.process_group_id)

        if parent_already_exited and not group_exists:
            if handle.stopped:
                logger.debug(
                    "%s (pid %s) already stopped (code %d); nothing to do",
                    handle.model_name,
                    pid,
                    proc.returncode,
                )
            else:
                logger.info(
                    "%s (pid %s) already exited with code %d",
                    handle.model_name,
                    pid,
                    proc.returncode,
                )
            handle.stopped = True
            return

        if parent_already_exited:
            logger.info(
                "%s (pid %s) already exited with code %d; "
                "stopping remaining process group",
                handle.model_name,
                pid,
                proc.returncode,
            )
        else:
            logger.info(
                "Stopping %s (pid %s) with SIGTERM",
                handle.model_name,
                pid,
            )

        try:
            group_signaled = _signal_process_group(handle, signal.SIGTERM)
        except Exception as exc:
            group_signaled = False
            signal_error = exc
        if not group_signaled and proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            except Exception as exc:
                signal_error = exc

        try:
            terminated = await _wait_for_stopped(handle, grace)
        except Exception as exc:
            signal_error = exc

        if not terminated:
            logger.warning(
                "%s (pid %s) did not exit in %ds, sending SIGKILL",
                handle.model_name,
                pid,
                grace,
            )
            try:
                group_signaled = _signal_process_group(
                    handle, signal.SIGKILL
                )
            except Exception as exc:
                group_signaled = False
                signal_error = exc
            if not group_signaled and proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                except Exception as exc:
                    signal_error = exc
            try:
                terminated = await _wait_for_stopped(handle, 5)
            except Exception as exc:
                signal_error = exc
            if not terminated:
                logger.error(
                    "%s (pid %s) could not be killed",
                    handle.model_name,
                    pid,
                )

        if not terminated:
            error = ProcessStopError(
                f"Could not confirm {handle.model_name} (pid {pid}) stopped"
            )
            if signal_error is not None:
                raise error from signal_error
            raise error

        logger.info("%s stopped", handle.model_name)
        handle.stopped = True
    except ProcessStopError:
        raise
    except Exception as exc:
        raise ProcessStopError(
            f"Could not confirm {handle.model_name} (pid {pid}) stopped"
        ) from exc
    finally:
        await _cancel_log_tasks(handle)


def _signal_process_group(handle: ProcessHandle, sig: int) -> bool:
    """Send a signal to a process group. Return False to use fallback."""
    pgid = handle.process_group_id
    if os.name != "posix" or pgid is None:
        return False
    try:
        os.killpg(pgid, sig)
        return True
    except ProcessLookupError:
        return handle.process.returncode is not None
    except OSError as exc:
        logger.warning(
            "Could not signal process group %s for %s: %s",
            pgid,
            handle.model_name,
            exc,
        )
        return False


def _process_group_exists(pgid: int | None) -> bool:
    """Return True if a process group still has live members."""
    if os.name != "posix" or pgid is None:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


async def _wait_for_stopped(handle: ProcessHandle, timeout: float) -> bool:
    """Wait until the tracked process has exited and its group is gone."""
    loop = asyncio.get_running_loop()
    end_time = loop.time() + timeout
    while loop.time() < end_time:
        parent_stopped = handle.process.returncode is not None
        group_stopped = not _process_group_exists(handle.process_group_id)
        if parent_stopped and group_stopped:
            return True
        await asyncio.sleep(0.1)
    return (
        handle.process.returncode is not None
        and not _process_group_exists(handle.process_group_id)
    )


async def _cancel_log_tasks(handle: ProcessHandle) -> None:
    """Cancel stdout/stderr log-draining tasks."""
    for task in (handle._stdout_task, handle._stderr_task):
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


def is_running(handle: ProcessHandle) -> bool:
    """Check if the process is still alive."""
    return handle.process.returncode is None
