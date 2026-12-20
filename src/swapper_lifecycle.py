"""Process, readiness, idle, and shutdown lifecycle for Swapper."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

import yaml

from src.config import (
    Config, ModelConfig, fill_port_placeholder, find_free_port, load_config,
)
from src.engine_slot import EngineSlot
from src.port_rewrite import (
    cleanup_temp_dir, is_script_command, rewrite_command,
)
from src.process_manager import ProcessHandle, ProcessStopError, is_running
from src.shutdown_hook import run_shutdown_hook

logger = logging.getLogger("src.swapper")


@dataclass(frozen=True)
class _LoadOutcome:
    kind: str
    handle: ProcessHandle | None = None


class _SwapSuperseded(Exception):
    pass


class _ShuttingDown(Exception):
    pass


class _ModelStartFailed(Exception):
    pass


class _CleanupFailed(Exception):
    pass


class _SwapperLifecycleMixin:
    """Process lifecycle implementation mixed into the public Swapper."""

    def _intent_outcome(self, generation: int) -> _LoadOutcome | None:
        """Return the terminal intent outcome, if this generation is stale."""
        if self._shutting_down:
            return _LoadOutcome("shutting_down")
        if generation != self._intent_generation:
            return _LoadOutcome("swap_superseded")
        return None

    def _raise_for_intent(self, generation: int, *, managed: bool) -> None:
        if not managed:
            return
        outcome = self._intent_outcome(generation)
        if outcome is None:
            return
        if outcome.kind == "shutting_down":
            raise _ShuttingDown
        raise _SwapSuperseded

    def _commit_started_handle(
        self, handle: ProcessHandle, slot: EngineSlot | None = None
    ) -> None:
        slot = self._slot if slot is None else slot
        slot.process = handle
        slot.model_name = handle.model_name
        slot.healthy = False
        slot.cleanup_failed = False
        self.stats.record_model_start(handle.model_name)

    def _commit_stopped_handle(
        self,
        handle: ProcessHandle,
        *,
        record_stop: bool,
        slot: EngineSlot | None = None,
    ) -> None:
        slot = self._slot if slot is None else slot
        if record_stop:
            self.stats.record_model_stop(handle.model_name)
        if slot.process is handle:
            slot.process = None
            slot.model_name = None
            slot.healthy = False
            slot.cleanup_failed = False
            # Multi-engine mode: this engine's poll ends with its process.
            if slot.metrics_poller is not None:
                slot.metrics_poller.cancel()
                slot.metrics_poller = None

    async def _stop_tracked(
        self,
        handle: ProcessHandle,
        *,
        record_stop: bool,
        slot: EngineSlot | None = None,
    ) -> None:
        """Join one owned attempt; retry only unfinished cleanup stages."""
        slot = self._slot if slot is None else slot

        async def stop_and_commit() -> None:
            failed = False
            try:
                await run_shutdown_hook(handle)
            except Exception:
                failed = True
            # Launcher cleanup is unconditional, even after hook failure.
            if not handle.local_cleanup_done:
                try:
                    await self._stop_process(handle)
                    handle.local_cleanup_done = True
                except Exception:
                    failed = True
            if failed:
                if slot.process is handle:
                    slot.healthy = False
                    slot.cleanup_failed = True
                raise ProcessStopError("Model lifecycle cleanup failed") from None
            if not handle.cleanup_committed:
                self._commit_stopped_handle(
                    handle, record_stop=record_stop, slot=slot
                )
                handle.cleanup_committed = True

        task = handle.cleanup_task
        if task is None or task.done():
            task = asyncio.create_task(
                stop_and_commit(), name=f"stop-{handle.model_name}"
            )
            handle.cleanup_task = task
        slot.cleanup_task = task
        cancelled = None
        try:
            # Repeated cancellation must never propagate into the owned task.
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError as exc:
                    cancelled = exc
                except ProcessStopError:
                    break
            if cancelled is not None:
                # Consume failures, preserving the owner's cancellation.
                task.exception()
                raise cancelled
            task.result()
        finally:
            if slot.cleanup_task is task and task.done():
                slot.cleanup_task = None

    async def _start_tracked(
        self,
        model_name: str,
        cmd: str,
        port: int,
        generation: int,
        *,
        managed: bool,
        mc: ModelConfig,
        slot: EngineSlot | None = None,
    ) -> ProcessHandle:
        """Start a process without allowing owner cancellation to orphan it.

        ``mc`` is the entry resolved before any await, so a config reload
        during the stop of the previous model cannot change what starts.
        """
        slot = self._slot if slot is None else slot
        shutdown_cmd, shutdown_timeout = mc.shutdown_cmd, mc.shutdown_timeout
        stop_grace = mc.stop_grace

        async def spawn() -> ProcessHandle:
            handle = await self._start_process(model_name, cmd, port)
            handle.shutdown_cmd = shutdown_cmd
            handle.shutdown_timeout = shutdown_timeout
            handle.stop_grace = stop_grace
            return handle

        task = asyncio.create_task(spawn(), name=f"start-{model_name}")
        slot.spawn_task = task
        try:
            try:
                handle = await asyncio.shield(task)
            except asyncio.CancelledError as cancel_exc:
                try:
                    while not task.done():
                        try:
                            await asyncio.shield(task)
                        except asyncio.CancelledError:
                            continue
                    handle = task.result()
                except asyncio.CancelledError:
                    slot.cancelled_owner_outcome = (
                        self._intent_outcome(generation)
                        if managed
                        else _LoadOutcome("model_start_failed")
                    )
                    if slot.cancelled_owner_outcome is None:
                        slot.cancelled_owner_outcome = _LoadOutcome(
                            "model_start_failed"
                        )
                    raise cancel_exc
                except Exception:
                    slot.cancelled_owner_outcome = (
                        self._intent_outcome(generation)
                        if managed
                        else _LoadOutcome("model_start_failed")
                    )
                    if slot.cancelled_owner_outcome is None:
                        slot.cancelled_owner_outcome = _LoadOutcome(
                            "model_start_failed"
                        )
                    raise cancel_exc

                self._commit_started_handle(handle, slot)
                try:
                    await self._stop_tracked(
                        handle, record_stop=not self._shutting_down, slot=slot
                    )
                except ProcessStopError:
                    slot.cancelled_owner_outcome = _LoadOutcome(
                        "process_cleanup_failed"
                    )
                else:
                    slot.cancelled_owner_outcome = (
                        self._intent_outcome(generation)
                        if managed
                        else None
                    )
                raise cancel_exc
            except Exception as exc:
                outcome = self._intent_outcome(generation) if managed else None
                if outcome is not None:
                    if outcome.kind == "shutting_down":
                        raise _ShuttingDown from exc
                    raise _SwapSuperseded from exc
                logger.error("Could not start model %s: %s", model_name, exc)
                raise _ModelStartFailed from exc
        finally:
            if slot.spawn_task is task and task.done():
                slot.spawn_task = None

        self._commit_started_handle(handle, slot)
        return handle

    async def _cleanup_for_terminal_outcome(
        self,
        handle: ProcessHandle,
        *,
        record_stop: bool,
        slot: EngineSlot | None = None,
    ) -> None:
        try:
            await self._stop_tracked(
                handle, record_stop=record_stop, slot=slot
            )
        except ProcessStopError as exc:
            raise _CleanupFailed from exc

    async def _ensure_model(
        self,
        model_name: str,
        intent_generation: int | None = None,
        *,
        slot: EngineSlot | None = None,
    ) -> ProcessHandle:
        """Ensure the named model is running and healthy under the lock.

        ``slot`` is the engine to use (default: the single-mode slot); a
        different model already running in it is stopped first.
        """
        slot = self._slot if slot is None else slot
        managed = intent_generation is not None
        generation = (
            self._intent_generation
            if intent_generation is None
            else intent_generation
        )
        self._raise_for_intent(generation, managed=managed)

        if (
            slot.model_name == model_name
            and slot.process is not None
            and is_running(slot.process)
            and slot.healthy
        ):
            return slot.process

        # Resolve the entry once; everything after the awaits below uses
        # this object, never a fresh lookup in a possibly reloaded config.
        mc = self.config.models.get(model_name)
        if mc is None:
            raise ValueError(f"Unknown model: {model_name}")

        swap_started: float | None = None
        stop_s: float | None = None
        if slot.process:
            slot.idle_generation += 1
            self._cancel_idle_timer(slot=slot)
            logger.info(
                "Swapping from %s to %s", slot.model_name, model_name
            )
            swap_started = time.monotonic()
            try:
                await self._stop_tracked(
                    slot.process,
                    record_stop=not self._shutting_down,
                    slot=slot,
                )
            except ProcessStopError as exc:
                raise _CleanupFailed from exc
            stop_s = time.monotonic() - swap_started
            self._raise_for_intent(generation, managed=managed)

        # One load = one start attempt (process start -> healthy).  Every
        # exit from here records exactly one outcome for this attempt; the
        # record is local to this frame, so nothing can leak or repeat.
        load_started = time.monotonic()
        try:
            handle = await self._start_until_healthy(
                model_name, mc, generation, managed, slot=slot
            )
        except BaseException as exc:
            bucket, kind = self._load_failure_kind(exc, slot)
            self.stats.record_load_outcome(model_name, bucket, kind)
            raise

        slot.healthy = True
        self.stats.record_load(
            model_name,
            time.monotonic() - load_started,
            stop_s=stop_s,
            swap=swap_started is not None,
        )
        if swap_started is not None:
            self.stats.record_swap(time.monotonic() - swap_started)
        return handle

    def _load_failure_kind(
        self, exc: BaseException, slot: EngineSlot | None = None
    ) -> tuple[str, str]:
        """Map the exception ending a started load to (bucket, kind).

        Kinds mirror the owner outcome mapping in Swapper._acquire_model
        and _finish_cancelled_owner (bucket "failed" or "abandoned").
        """
        if isinstance(exc, _SwapSuperseded):
            return "abandoned", "swap_superseded"
        if isinstance(exc, _ShuttingDown):
            return "abandoned", "shutting_down"
        if isinstance(exc, _CleanupFailed):
            return "failed", "process_cleanup_failed"
        if isinstance(exc, TimeoutError):
            return "failed", "swap_timeout"
        if isinstance(exc, asyncio.CancelledError):
            # Read (not consume) the outcome the cancel path published.
            slot = self._slot if slot is None else slot
            outcome = slot.cancelled_owner_outcome
            if outcome is not None:
                kind = outcome.kind
            elif slot.process is not None and not slot.healthy:
                kind = "process_cleanup_failed"
            else:
                kind = "cancelled"
            if kind in ("model_start_failed", "process_cleanup_failed"):
                return "failed", kind
            return "abandoned", kind
        return "failed", "model_start_failed"

    async def _start_until_healthy(
        self,
        model_name: str,
        mc: ModelConfig,
        generation: int,
        managed: bool,
        *,
        slot: EngineSlot | None = None,
    ) -> ProcessHandle:
        """Start the model process and wait until its health check passes."""
        slot = self._slot if slot is None else slot
        logger.info("Starting model %s", model_name)
        handle = await self._start_tracked(
            model_name,
            mc.cmd,
            mc.port,
            generation,
            managed=managed,
            mc=mc,
            slot=slot,
        )

        try:
            self._raise_for_intent(generation, managed=managed)
        except (_SwapSuperseded, _ShuttingDown):
            await self._cleanup_for_terminal_outcome(
                handle, record_stop=not self._shutting_down, slot=slot
            )
            raise

        readiness = asyncio.create_task(
            self._wait_for_ready(
                handle.port,
                timeout=self.timeout,
                client=self._client,
            ),
            name=f"ready-{model_name}",
        )
        slot.readiness_task = readiness
        slot.readiness_model = model_name
        try:
            try:
                await asyncio.shield(readiness)
            except TimeoutError:
                logger.error(
                    "Model %s on port %d did not become ready",
                    model_name,
                    handle.port,
                )
                await self._cleanup_for_terminal_outcome(
                    handle, record_stop=not self._shutting_down, slot=slot
                )
                self._raise_for_intent(generation, managed=managed)
                raise
            except asyncio.CancelledError as cancel_exc:
                externally_cancelled = (
                    asyncio.current_task() is not None
                    and asyncio.current_task().cancelling() > 0
                )
                if externally_cancelled and not readiness.done():
                    readiness.cancel()
                # Consume any terminal child result without allowing a
                # concurrent timeout/error to replace owner cancellation.
                try:
                    await readiness
                except (asyncio.CancelledError, Exception):
                    pass
                try:
                    await self._cleanup_for_terminal_outcome(
                        handle, record_stop=not self._shutting_down, slot=slot
                    )
                except _CleanupFailed:
                    if externally_cancelled:
                        slot.cancelled_owner_outcome = _LoadOutcome(
                            "process_cleanup_failed"
                        )
                        raise cancel_exc
                    raise
                if externally_cancelled:
                    slot.cancelled_owner_outcome = (
                        self._intent_outcome(generation)
                        if managed
                        else None
                    )
                    raise cancel_exc
                self._raise_for_intent(generation, managed=managed)
                raise
            except Exception:
                await self._cleanup_for_terminal_outcome(
                    handle, record_stop=not self._shutting_down, slot=slot
                )
                self._raise_for_intent(generation, managed=managed)
                raise _ModelStartFailed from None
        finally:
            if slot.readiness_task is readiness and readiness.done():
                slot.readiness_task = None
                slot.readiness_model = None

        try:
            self._raise_for_intent(generation, managed=managed)
        except (_SwapSuperseded, _ShuttingDown):
            await self._cleanup_for_terminal_outcome(
                handle, record_stop=not self._shutting_down, slot=slot
            )
            raise

        return handle

    def _schedule_idle_timer(self, slot: EngineSlot | None = None) -> None:
        """Arm idle unload when enabled and no model requests are active."""
        slot = self._slot if slot is None else slot
        if self.idle_timeout <= 0 or slot.active_requests > 0:
            return
        if slot.stop_only_operation is not None or self._swapping:
            return
        if slot.load_task is not None:
            return
        if not (slot.process and slot.healthy and is_running(slot.process)):
            return

        slot.idle_generation += 1
        generation = slot.idle_generation
        self._cancel_idle_timer(slot=slot)
        slot.idle_timer_expired = False
        unload = (
            self._idle_unload_after_timeout(generation, slot)
            if self.multi_engine
            else self._idle_unload_after_timeout(generation)
        )
        slot.idle_task = asyncio.create_task(unload, name="idle-unload")

    def _cancel_idle_timer(
        self, *, force: bool = False, slot: EngineSlot | None = None
    ) -> asyncio.Task | None:
        """Cancel the pending idle timer if it has not started unloading."""
        slot = self._slot if slot is None else slot
        task = slot.idle_task
        if task is None:
            return None
        if task.done():
            slot.idle_task = None
            return None
        if force or not slot.idle_timer_expired:
            slot.idle_task = None
            task.cancel()
            return task
        return None

    def _slot_lock(self, slot: EngineSlot) -> asyncio.Lock:
        """Lock serializing lifecycle work: global in single mode, per
        engine in multi-engine mode (so one engine's start or stop never
        waits for another's)."""
        return slot.lock if self.multi_engine else self._lock

    async def _idle_unload_after_timeout(
        self, generation: int, slot: EngineSlot | None = None
    ) -> None:
        """Stop the slot's model when it has been idle long enough."""
        current_task = asyncio.current_task()
        slot = self._slot if slot is None else slot
        try:
            await asyncio.sleep(self.idle_timeout)
            slot.idle_timer_expired = True
            async with self._slot_lock(slot):
                if generation != slot.idle_generation:
                    return
                if slot.active_requests > 0:
                    return
                if self._shutting_down or self._swapping:
                    return
                if slot.stop_only_operation is not None:
                    return
                if slot.load_task is not None:
                    return
                if not (
                    slot.process and slot.healthy and is_running(slot.process)
                ):
                    return

                handle = slot.process
                model_name = slot.model_name
                logger.info(
                    "Idle timeout reached for %s; unloading model",
                    model_name,
                )
                # A zero timeout cannot schedule this coroutine in normal
                # operation; retaining the legacy direct-helper behavior for
                # that impossible timer state keeps shutdown recovery usable.
                owns_stop_only = self.idle_timeout > 0
                if owns_stop_only:
                    slot.stop_only_operation = "idle"
                try:
                    try:
                        await self._stop_tracked(
                            handle, record_stop=True, slot=slot
                        )
                    except ProcessStopError as exc:
                        logger.error("Idle unload failed: %s", exc)
                finally:
                    # Cleanup has already published confirmed success or the
                    # retained-handle failure marker before this is cleared.
                    if owns_stop_only:
                        slot.stop_only_operation = None
        except asyncio.CancelledError:
            pass
        finally:
            slot.idle_timer_expired = False
            if slot.idle_task is current_task:
                slot.idle_task = None
            self._forget_engine_if_empty(slot)

    def control_apply_settings(
        self,
        *,
        automatic_switch: bool,
        quick_switch: bool,
        idle_timeout_seconds: float,
    ) -> str:
        """Apply the complete runtime settings representation atomically."""
        if self._shutting_down:
            return "shutting_down"
        if self.multi_engine and (automatic_switch or quick_switch):
            return "setting_not_supported"
        timeout_changed = self.idle_timeout != idle_timeout_seconds
        self.automatic_switch = automatic_switch
        self.quick_switch = quick_switch
        self.idle_timeout = idle_timeout_seconds
        if not timeout_changed:
            return "success"

        for slot in self._slots:
            slot.idle_generation += 1
            idle_cleanup_committed = slot.stop_only_operation == "idle"
            self._cancel_idle_timer(
                force=not idle_cleanup_committed, slot=slot
            )
            if not idle_cleanup_committed:
                self._schedule_idle_timer(slot)
        return "success"

    async def control_unload_model(self) -> str:
        """Stop the tracked model, or succeed unchanged when none exists.

        In multi-engine mode this stops the only engine; with several
        engines it returns ``several_engines_running``. Crashed engines
        are not counted (``_live_slots``); with no other engine they are
        stopped now, so their shutdown hooks run.
        """
        if self._shutting_down:
            return "shutting_down"
        if self.multi_engine:
            slots = self._live_slots()
            if not slots:
                return await self._unload_dead_engines()
            if len(slots) > 1:
                return "several_engines_running"
            return await self._unload_engine(slots[0])
        if self._slot.stop_only_operation is not None or self._swapping:
            return "control_busy"
        return await self._unload_slot(self._slot)

    async def _unload_dead_engines(self) -> str:
        """Stop every crashed slot at once; the first failure wins."""
        results = await asyncio.gather(
            *(self._unload_engine(slot) for slot in list(self._slots))
        )
        return next(
            (kind for kind in results if kind != "success"), "success"
        )

    async def _unload_engine(self, slot: EngineSlot) -> str:
        """Stop one multi-engine slot unless it is loading or stopping."""
        if slot.stop_only_operation is not None or slot.load_task is not None:
            return "control_busy"
        return await self._unload_slot(slot)

    async def _unload_slot(self, slot: EngineSlot) -> str:
        """Stop the slot's tracked process as one stop-only operation."""
        # Publish stop-only ownership before the first await so later model
        # admissions cannot overtake this operation.
        slot.stop_only_operation = "manual"
        slot.idle_generation += 1
        self._cancel_idle_timer(force=True, slot=slot)
        try:
            async with self._slot_lock(slot):
                handle = slot.process
                if handle is None:
                    return "success"
                try:
                    await self._stop_tracked(
                        handle, record_stop=True, slot=slot
                    )
                except ProcessStopError:
                    return "process_cleanup_failed"
                return "success"
        finally:
            # _stop_tracked commits success or marks retained cleanup failure
            # before control ownership is released.
            slot.stop_only_operation = None
            self._forget_engine_if_empty(slot)

    def _forget_engine_if_empty(self, slot: EngineSlot) -> None:
        """Multi-engine mode: drop a slot that tracks nothing any more.

        A slot whose stop failed keeps its process (lifecycle
        ``cleanup_failed``) and stays until a later stop succeeds.
        """
        if not self.multi_engine or slot not in self._slots:
            return
        if (
            slot.process is None
            and slot.load_task is None
            and slot.stop_only_operation is None
        ):
            self._cancel_idle_timer(force=True, slot=slot)
            self._slots.remove(slot)

    async def shutdown(self) -> None:
        """Stop lifecycle work, close the client, and clean temp files."""
        if not self._shutting_down:
            self._shutting_down = True
            self._intent_generation += 1
            self._desired_model = None
            for slot in self._slots:
                readiness = slot.readiness_task
                if readiness is not None and not readiness.done():
                    readiness.cancel()
            # Publish shutdown synchronously, but keep live waiters pending
            # until the active owner's cleanup result establishes whether
            # shutting_down or process_cleanup_failed takes precedence.
            if not self._swapping:
                self._resolve_waiters(
                    lambda waiter: True,
                    _LoadOutcome("shutting_down"),
                    resolve_legacy=True,
                )

        if self.multi_engine:
            try:
                stop_error = await self._stop_all_engines()
            finally:
                await self._close_shared_resources()
            if stop_error is not None:
                raise stop_error
            return

        idle_task = self._cancel_idle_timer(force=True)
        if idle_task:
            with suppress(asyncio.CancelledError):
                await idle_task

        stop_error: ProcessStopError | None = None
        try:
            async with self._lock:
                if self._slot.process:
                    try:
                        await self._stop_tracked(
                            self._slot.process, record_stop=False
                        )
                    except ProcessStopError as exc:
                        stop_error = exc
                waiter_outcome = _LoadOutcome(
                    "process_cleanup_failed"
                    if stop_error is not None
                    else "shutting_down"
                )
                self._resolve_waiters(
                    lambda waiter: True,
                    waiter_outcome,
                    resolve_legacy=True,
                )
                self._desired_model = None
                self._swapping = False
        finally:
            await self._close_shared_resources()

        if stop_error is not None:
            raise stop_error

    async def _stop_all_engines(self) -> ProcessStopError | None:
        """Multi-engine shutdown: let loads end, then stop every engine at
        once. Returns the first stop failure, if any."""
        loads = [
            slot.load_task for slot in self._slots
            if slot.load_task is not None
        ]
        # Each load sees the shutdown and cleans up its own start.
        await asyncio.gather(*loads, return_exceptions=True)
        idle_tasks = [
            task for slot in list(self._slots)
            if (task := self._cancel_idle_timer(force=True, slot=slot))
        ]
        for task in idle_tasks:
            with suppress(asyncio.CancelledError):
                await task

        async def stop(slot: EngineSlot) -> None:
            async with slot.lock:
                if slot.process is not None:
                    await self._stop_tracked(
                        slot.process, record_stop=False, slot=slot
                    )

        results = await asyncio.gather(
            *(stop(slot) for slot in list(self._slots)),
            return_exceptions=True,
        )
        for slot in list(self._slots):
            self._forget_engine_if_empty(slot)
        stop_error: ProcessStopError | None = None
        for result in results:
            if isinstance(result, ProcessStopError):
                stop_error = stop_error or result
            elif isinstance(result, BaseException):
                raise result
        return stop_error

    async def _close_shared_resources(self) -> None:
        await self._engine_poller.close()
        if self._client:
            await self._client.close()
            self._client = None
        if self._temp_dir:
            cleanup_temp_dir(self._temp_dir)
            self._temp_dir = None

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
