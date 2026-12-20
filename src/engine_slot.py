"""Per-engine state: one model server process and the work tied to it.

The Swapper keeps its engines in a registry of EngineSlot objects. Single
mode uses exactly one slot, reused for whichever model is loaded; the
switching layer (desired model, intent generation, queue, the lock) stays
on the Swapper.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from src.process_manager import ProcessHandle


@dataclass(eq=False)
class EngineSlot:
    """Mutable state of one engine; the Swapper owns all transitions."""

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
    # Requests in flight from validation to finish, including queue and
    # model-load wait (utilized time).
    busy_requests: int = 0
