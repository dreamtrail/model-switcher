"""Config reload for Swapper: rewrite model commands, apply a new config."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from pathlib import Path

import yaml

from src.config import (
    Config, fill_port_placeholder, find_free_port, load_config,
)
from src.port_rewrite import is_script_command, rewrite_command

logger = logging.getLogger("src.swapper")


class _SwapperReloadMixin:
    """Config reload and command rewriting for Swapper."""

    def _rewrite_commands(
        self,
        config: Config,
        model_ids: Iterable[str] | None = None,
        *,
        generation: int = 0,
    ) -> None:
        """Rewrite model commands of ``config`` to use their assigned ports.

        For script files, copies to temp dir and rewrites port flags.
        For direct commands, replaces port flags in the command string;
        a direct command whose ${PORT} the loader already filled in
        (``port_filled``) is left as is, so the port appears once.
        ``model_ids`` limits the rewrite (default: every model);
        ``generation`` keeps reload copies apart from earlier ones.
        """
        if self._temp_dir is None:
            return
        ids = config.models if model_ids is None else model_ids
        for model_id in ids:
            mc = config.models[model_id]
            if mc.port_filled and not is_script_command(mc.cmd):
                continue
            rewritten_cmd, _temp_path = rewrite_command(
                mc.cmd,
                mc.port,
                temp_dir=self._temp_dir,
                model_id=model_id,
                generation=generation,
            )
            mc.cmd = rewritten_cmd

    def control_reload_config(self) -> tuple[str, dict | str | None]:
        """Re-read the config file and swap in the result in one step.

        Returns ``(kind, detail)``. On ``"success"`` detail is the summary
        ``{added, removed, changed, running_changed}`` (multi-engine mode
        adds ``running_changed_models``, the sorted ids behind
        ``running_changed``); on
        ``"config_invalid"`` it is a short error message and the old config
        stays in use. ``"shutting_down"`` and ``"control_busy"`` carry None.

        Unchanged entries keep their ModelConfig (port, rewritten command,
        temp script). An entry counts as changed when its config text
        changed or, in script mode, the script file's contents changed.
        New and changed entries get fresh ports and fresh
        temp script names. Running processes are never touched: each keeps
        the settings it was started with until its next start.
        """
        if self._shutting_down:
            return "shutting_down", None
        if self._swapping or any(
            slot.stop_only_operation is not None or slot.load_task is not None
            for slot in self._slots
        ):
            return "control_busy", None
        path = self.config_path
        if path is None:
            return "config_invalid", "Config file path is not known"

        try:
            new_config = load_config(path)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            message = _reload_error(exc, path)
            logger.error("Config reload failed: %s", message)
            return "config_invalid", message

        old_config = self.config
        added: list[str] = []
        changed: list[str] = []
        for model_id, mc in new_config.models.items():
            old = old_config.models.get(model_id)
            if old is None:
                added.append(model_id)
            elif old.spec is None or old.spec != mc.spec:
                changed.append(model_id)
            else:
                new_config.models[model_id] = old
        removed = [
            model_id for model_id in old_config.models
            if model_id not in new_config.models
        ]

        # Fresh ports must not collide with kept entries, with each other,
        # or with the process that is running now.
        fresh = added + changed
        reserved = {
            mc.port for model_id, mc in new_config.models.items()
            if model_id not in fresh
        }
        for slot in self._slots:
            if slot.process is not None:
                reserved.add(slot.process.port)
        for model_id in fresh:
            mc = new_config.models[model_id]
            mc.port = find_free_port(reserved)
            reserved.add(mc.port)
            mc.cmd = mc.spec[0]
            # Same as startup: fill in ${PORT} with the new port before
            # the rewrite below (which then leaves a filled direct command
            # alone and copies a script).
            fill_port_placeholder(mc)

        # The counter moves only when the reload succeeds. A failed
        # attempt may leave unused copies; the next attempt overwrites them.
        generation = self._config_generation + 1
        try:
            self._rewrite_commands(new_config, fresh, generation=generation)
        except (OSError, ValueError) as exc:
            message = _reload_error(exc, path)
            logger.error("Config reload failed: %s", message)
            return "config_invalid", message

        for name, group in new_config.variants.items():
            old_group = old_config.variants.get(name)
            if old_group is not None and old_group.active in group.variants:
                group.active = old_group.active

        running_models = [
            slot.model_name for slot in self._slots
            if slot.process is not None and slot.model_name is not None
        ]
        changed_running = [
            model for model in running_models
            if model in changed or model in removed
        ]
        running_changed = bool(changed_running)
        running = ", ".join(sorted(changed_running))
        # One synchronous assignment: no await between check and swap.
        self.config = new_config
        self._config_generation = generation
        logger.info(
            "Config reloaded: added %s, removed %s, changed %s%s",
            ", ".join(added) or "none",
            ", ".join(removed) or "none",
            ", ".join(changed) or "none",
            (
                (
                    f"; running models {running} keep their old settings "
                    "until they stop"
                    if len(changed_running) > 1
                    else f"; running model {running} keeps its old "
                    "settings until it stops"
                )
                if running_changed else ""
            ),
        )
        # Writes only if an active variant changed (a removed variant falls
        # back to its default) or variant models were added or removed.
        self._save_variant_state()
        summary = {
            "added": added,
            "removed": removed,
            "changed": changed,
            "running_changed": running_changed,
        }
        if self.multi_engine:
            summary["running_changed_models"] = sorted(changed_running)
        return "success", summary


_MAX_ERROR_LENGTH = 300


def _reload_error(exc: BaseException, config_path: Path) -> str:
    """Reload error text that shows no paths and no file contents.

    The control panel must not display model commands or the config path
    (docs/CONTROL.md), so only the config file's base name appears, and
    YAML errors keep the problem and line/column but drop the quoted source
    snippet.
    """
    name = Path(config_path).name
    if isinstance(exc, yaml.MarkedYAMLError):
        text = f"Invalid YAML in {name}: {exc.problem or 'syntax error'}"
        mark = exc.problem_mark
        if mark is not None:
            text += f" (line {mark.line + 1}, column {mark.column + 1})"
    elif isinstance(exc, yaml.YAMLError):
        text = f"Invalid YAML in {name}"
    elif isinstance(exc, FileNotFoundError) and exc.filename is None:
        # load_config's own "not found" error carries the full path.
        text = f"Config file not found: {name}"
    elif isinstance(exc, OSError):
        reason = exc.strerror or type(exc).__name__
        target = Path(exc.filename).name if exc.filename else name
        text = f"{reason}: {target}"
    else:
        text = str(exc)
    # Belt and braces: never leak the absolute path in any other message.
    text = text.replace(str(config_path), name)
    return _short_error(text)


def _short_error(text: str) -> str:
    """One-line, bounded error text for the control API and logs."""
    text = " ".join(text.split()) or "unknown error"
    if len(text) > _MAX_ERROR_LENGTH:
        text = text[: _MAX_ERROR_LENGTH - 3] + "..."
    return text
