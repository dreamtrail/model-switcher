"""Per-engine state: one model server process and the work tied to it.

The Swapper keeps its engines in a registry of EngineSlot objects. Single
mode uses exactly one slot, reused for whichever model is loaded; the
switching layer (desired model, intent generation, queue, the lock) stays
on the Swapper. Multi-engine mode (``--multi-engine``) holds one slot per
public model name that is running, loading or stopping; each slot then
uses its own ``lock`` and shared ``load_task``.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from src.process_manager import ProcessHandle

if TYPE_CHECKING:
    from src.engine_metrics import EngineCounterPoller
    from src.swapper_lifecycle import _LoadOutcome


@dataclass(eq=False)
class EngineSlot:
    """Mutable state of one engine; the Swapper owns all transitions."""

    # Public model name this slot serves (multi-engine mode; None in
    # single mode, where the slot is reused for every model).
    name: str | None = None
    # Tracked process and the model it runs (kept after a failed cleanup).
    process: ProcessHandle | None = None
    model_name: str | None = None
    # True once the readiness check passed for ``process``.
    healthy: bool = False
    # Owned start, readiness and stop tasks of the current attempt.
    spawn_task: asyncio.Task | None = None
    readiness_task: asyncio.Task | None = None
    readiness_model: str | None = None
    cleanup_task: asyncio.Task | None = None
    # Result published by a cancelled start/readiness wait of this slot.
    cancelled_owner_outcome: _LoadOutcome | None = None
    # Multi-engine mode: the shared load every request for ``target``
    # joins, and the lock serializing this slot's starts and stops.
    load_task: asyncio.Task | None = None
    target: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # "idle" or "manual" while a stop without a following start runs.
    stop_only_operation: str | None = None
    # The tracked process could not be stopped.
    cleanup_failed: bool = False
    # Idle unload timer.
    idle_task: asyncio.Task | None = None
    idle_timer_expired: bool = False
    idle_generation: int = 0
    # Model requests being proxied ("Active now").
    active_requests: int = 0
    # Multi-engine mode: this engine's generated-token poller, made on
    # its first decode and cancelled when its process stops.
    metrics_poller: EngineCounterPoller | None = None
