"""Multi-engine mode (``--multi-engine``): several engines run at once.

Each running, loading or stopping model has its own EngineSlot, keyed by
its public name; a model runs one variant at a time. Every start runs as
one shared load task per slot (``EngineSlot.load_task``) that requests and
control calls for the same target join. Starts and stops reuse the
cancellation-safe lifecycle helpers with the slot's own lock, so work on
one engine never blocks requests to another. The single-mode switching
layer (quick switch, supersede, automatic switch, the request queue) is
not used here.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from src.config import VARIANT_SEPARATOR
from src.engine_metrics import EngineCounterPoller
from src.engine_slot import EngineSlot
from src.process_manager import is_running
from src.swapper_admission import _LOAD_ERRORS, _load_error_outcome
from src.swapper_lifecycle import _LoadOutcome, _ShuttingDown

logger = logging.getLogger("src.swapper")

# Lifecycle names in the order a combined state reports them (first wins).
_LIFECYCLE_ORDER = (
    "shutting_down", "unloading", "loading", "ready", "cleanup_failed", "idle",
)


def _split_model_id(model_id: str) -> tuple[str, str | None]:
    """Public name and variant (or None) of an internal model id."""
    name, separator, variant = model_id.partition(VARIANT_SEPARATOR)
    return name, (variant if separator else None)


class _SwapperEnginesMixin:
    """Engine registry, admission and control for multi-engine mode."""

    def _engine_slot(self, name: str) -> EngineSlot | None:
        """The slot of public model ``name``, or None."""
        for slot in self._slots:
            if slot.name == name:
                return slot
        return None

    @staticmethod
    def _slot_running(slot: EngineSlot) -> bool:
        """The slot's process is alive and passed its health check."""
        return bool(
            slot.process and slot.healthy and is_running(slot.process)
        )

    def _slot_in_use(self, slot: EngineSlot) -> bool:
        """The slot is running, loading or stopping an engine, or holds a
        process whose stop failed."""
        return (
            slot.load_task is not None
            or slot.stop_only_operation is not None
            or slot.cleanup_failed
            or self._slot_running(slot)
        )

    def _live_slots(self) -> list[EngineSlot]:
        """Slots that count as engines (``_slot_in_use``). A slot whose
        process died (crashed) is left out; it stays registered so a later
        request, stop or shutdown still cleans it up."""
        return [slot for slot in self._slots if self._slot_in_use(slot)]

    def _slot_poller(self, slot: EngineSlot) -> EngineCounterPoller:
        """The slot's own generated-token poller (multi-engine mode), so
        decodes on one engine never cancel another engine's poll."""
        if slot.metrics_poller is None:
            slot.metrics_poller = EngineCounterPoller(self.stats)
        return slot.metrics_poller

    def _slot_lifecycle(self, slot: EngineSlot) -> str:
        if self._shutting_down:
            return "shutting_down"
        if slot.stop_only_operation is not None:
            return "unloading"
        if slot.load_task is not None:
            return "loading"
        if self._slot_running(slot):
            return "ready"
        if slot.cleanup_failed:
            return "cleanup_failed"
        return "idle"

    def _engine_admit(
        self, name: str, target: str, *, automatic: bool
    ) -> tuple[_LoadOutcome | None, EngineSlot | None]:
        """Admit one request or control start without awaiting.

        Returns ``(outcome, slot)``; outcome None means "await the slot's
        load task". ``automatic`` (a client request) may start an engine
        only while no engine is running, loading or stopping.
        """
        if self._shutting_down:
            return _LoadOutcome("shutting_down"), None
        slot = self._engine_slot(name)
        if slot is not None:
            if slot.stop_only_operation is not None:
                return _LoadOutcome("control_busy"), slot
            if slot.load_task is not None:
                if slot.target == target:
                    return None, slot
                return _LoadOutcome("switch_in_progress"), slot
            if self._slot_running(slot) and slot.model_name == target:
                return _LoadOutcome("success", slot.process), slot
        if automatic and any(
            self._slot_in_use(other) for other in self._slots
        ):
            return _LoadOutcome("engine_not_running"), slot

        if slot is None:
            slot = EngineSlot(name=name)
            self._slots.append(slot)
        slot.target = target
        slot.load_task = asyncio.create_task(
            self._run_engine_load(slot, target), name=f"load-{target}"
        )
        return None, slot

    async def _engine_acquire(
        self,
        name: str,
        target: str,
        *,
        automatic: bool,
        on_admit: Callable[[], None] | None = None,
    ) -> tuple[_LoadOutcome, EngineSlot | None]:
        """Join or start the load of ``target`` in the slot of ``name``.

        ``on_admit`` runs right after an admission that joins, starts, or
        already has the target, before any await. A cancelled caller
        leaves the shared load running.
        """
        outcome, slot = self._engine_admit(name, target, automatic=automatic)
        if on_admit is not None and (
            outcome is None or outcome.kind == "success"
        ):
            on_admit()
        if outcome is not None:
            return outcome, slot
        return await asyncio.shield(slot.load_task), slot

    async def _run_engine_load(
        self, slot: EngineSlot, target: str
    ) -> _LoadOutcome:
        """The shared load: stop another variant in the slot, then start
        ``target`` and wait until it is healthy."""
        # Only shutdown moves the intent generation in multi-engine mode,
        # so the managed load stops (and cleans up) on shutdown only.
        generation = self._intent_generation
        try:
            async with slot.lock:
                try:
                    handle = await self._ensure_model(
                        target, generation, slot=slot
                    )
                except _ShuttingDown:
                    outcome = _LoadOutcome("shutting_down")
                except _LOAD_ERRORS as exc:
                    outcome = _load_error_outcome(exc)
                except Exception:
                    logger.exception("Could not load model %s", target)
                    outcome = _LoadOutcome("model_start_failed")
                else:
                    outcome = _LoadOutcome("success", handle)
        finally:
            if slot.load_task is asyncio.current_task():
                slot.load_task = None
                slot.target = None
            slot.cancelled_owner_outcome = None
            self._forget_engine_if_empty(slot)
        if outcome.kind == "success":
            self._schedule_idle_timer(slot)
        return outcome

    async def control_start_engine(
        self, model_name: str, variant: str | None = None
    ) -> str:
        """Start one engine (multi-engine mode) without stopping others.

        Another running variant of the same model is stopped first. Same
        validation and variant publishing as ``control_load_model``.
        """
        kind, target, on_admit = self._control_target(model_name, variant)
        if kind is not None:
            return kind
        outcome, _slot = await self._engine_acquire(
            model_name, target, automatic=False, on_admit=on_admit
        )
        return outcome.kind

    async def control_stop_engine(self, model_name: str) -> str:
        """Stop one engine; a known model that is not running is a no-op."""
        if self._shutting_down:
            return "shutting_down"
        slot = self._engine_slot(model_name)
        if slot is None:
            if model_name in self.config.public_names():
                return "success"
            return "unknown_model"
        return await self._unload_engine(slot)

    def _engine_entry(
        self, slot: EngineSlot, model_id: str, lifecycle: str
    ) -> dict:
        name, variant = _split_model_id(model_id)
        return {
            "model": name,
            "variant": variant,
            "lifecycle": lifecycle,
            "inflight_requests": slot.active_requests,
        }

    def _engine_entries(self, single_lifecycle: str) -> list[dict]:
        """The ``engines`` list of the control state (both modes)."""
        if not self.multi_engine:
            slot = self._slot
            if self._swapping and self._desired_model is not None:
                model_id = self._desired_model
            else:
                model_id = (
                    slot.model_name if slot.process is not None else None
                )
            if model_id is None:
                return []
            return [self._engine_entry(slot, model_id, single_lifecycle)]
        entries = []
        for slot in self._live_slots():
            model_id = (
                slot.target if slot.load_task is not None else slot.model_name
            ) or slot.name
            entries.append(
                self._engine_entry(slot, model_id, self._slot_lifecycle(slot))
            )
        return entries

    def _engine_scalars(self) -> tuple[str | None, str | None, str, int]:
        """Multi-engine ``(active_model, pending_model, lifecycle,
        inflight)``: the one engine when exactly one exists, idle when
        none, and no active model when several exist. Crashed slots are
        not counted (``_live_slots``)."""
        slots = self._live_slots()
        if not slots:
            lifecycle = "shutting_down" if self._shutting_down else "idle"
            return None, None, lifecycle, 0
        if len(slots) == 1:
            slot = slots[0]
            lifecycle = self._slot_lifecycle(slot)
            active = slot.model_name if self._slot_running(slot) else None
            pending = slot.target if slot.load_task is not None else None
            return active, pending, lifecycle, slot.active_requests
        lifecycles = {self._slot_lifecycle(slot) for slot in slots}
        lifecycle = next(
            name for name in _LIFECYCLE_ORDER if name in lifecycles
        )
        return None, None, lifecycle, self._total_active_requests()

    def _total_active_requests(self) -> int:
        return sum(slot.active_requests for slot in self._slots)

    def _running_engines(self) -> list[EngineSlot]:
        return [slot for slot in self._slots if self._slot_running(slot)]
