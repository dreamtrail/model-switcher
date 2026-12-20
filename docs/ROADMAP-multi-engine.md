# Roadmap: multi-engine

- **Roadmap ID:** R-20261220-multi-engine
- **Status:** closed
- **Branch:** roadmap/multi-engine
- **Base:** master @ c21d0e7
- **Integration target:** master

## Outcome
With `--multi-engine`, several model servers run at the same time. The user starts and stops each one on `/control` or with the control API; the switcher routes each request to its model's engine. Without the flag, the switcher behaves exactly as today, including automatic and quick switching.

Agreed rules (owner, 2026-12-20; scoping in `artifacts/P-20261220-02/plan.md`):
- The mode is chosen at startup with `--multi-engine`; it is not a runtime setting.
- A request without a model goes to the only running engine; with several running it gets 400.
- One variant per model: starting another variant of a model stops the running one first.
- A request for a stopped model starts it only when no engine is running; otherwise it gets the existing "not running" error.
- Automatic and quick switching are single-mode only.
- New endpoints `PUT`/`DELETE /api/v1/control/engines/{model}`; existing endpoints and state keys keep working; GET state adds an `engines` list.
- Shutdown stops engines in parallel; `control_busy` applies only to the affected engine.
- Upstream log lines get a `[model]` prefix in multi mode only.

## Non-goals
- No VRAM or memory tracking, no automatic eviction.
- No switching between modes at runtime.
- No YAML top-level settings.
- No change to single mode behavior, API responses or logs.

## Milestones
### 1. Per-engine slot, single mode unchanged
- **Status:** complete
- **Acceptance:**
  - [x] Per-model state (process, health, in-flight, idle timer, start/stop/cleanup tasks) lives in one slot object; the swapper holds a registry of slots capped at 1.
  - [x] No behavior change: full test suite passes with no test logic changes beyond renames needed by the refactor.
- **Candidate work:** extract `EngineSlot` from `src/swapper.py:85-108` and the lifecycle mixins; keep old attribute names as properties.
- **Dependencies / risks:** prerequisite for every later milestone, bounded to a refactor. Cancellation and cleanup paths are the riskiest part.

### 2. Two engines serve requests at once
- **Status:** complete
- **Acceptance:**
  - [x] Real-process E2E: with `--multi-engine`, start two models through the new endpoints, requests to each reach the right engine, stop one, the other keeps serving.
  - [x] Routing, variant, auto-start-when-idle, per-engine idle timeout, parallel shutdown and reload (`running_changed` per engine) follow the agreed rules, covered by tests.
  - [x] Engine-metrics polling works per engine.
- **Candidate work:** registry without the cap; new control endpoints; `engines` list in state.

### 3. Control panel per engine
- **Status:** complete
- **Acceptance:**
  - [x] In multi mode, `/control` lists engines with state and a Start/Stop button each; switching settings are hidden; single mode panel unchanged.

### 4. Stats, logs and docs
- **Status:** complete
- **Acceptance:**
  - [x] Stats page and `/stats/json` show all running engines; upstream lines carry `[model]` in multi mode.
  - [x] docs/CONTROL.md, ARCHITECTURE.md, CLI.md and a decision entry describe the mode; README mentions it.

## Progress
- 2026-12-20: roadmap created from scoping `artifacts/P-20261220-02/plan.md`. Milestone 1 started as P-20261220-03.
- 2026-12-20: milestone 1 complete (P-20261220-03): `src/engine_slot.py` holds per-model state, registry capped at 1; full suite 1671 → 1671 passed, no test edits, independent review PASS (`artifacts/P-20261220-03/plan.md`). Carry into M2: `_cancelled_owner_outcome` must become per load/slot; `busy_requests` also counts queued requests (keep global or split); idle task is tied to its slot. Next: milestone 2.
- 2026-12-20: milestone 2 in progress. P-20261220-04 done: `--multi-engine` core in `src/swapper_engines.py`, per-engine start/stop endpoints, routing, variants, per-engine idle, parallel shutdown; real-process E2E `tests/test_multi_engine_e2e.py`; full suite 1700 passed; review PASS after one repair (crashed engine was still counted) (`artifacts/P-20261220-04/plan.md`). For M4 docs: in multi mode a client disconnect does not cancel a load, and joins have no queue limit. Next: P-20261220-05 (reload, engine metrics, control_busy, two leftover minors).
- 2026-12-20: milestone 2 complete. P-20261220-05 done: per-engine reload (`running_changed_models` in multi mode), one engine-metrics poller per engine, per-engine control_busy tests, crashed/failed-stop slot leftovers; full suite 1711 passed; review PASS (`artifacts/P-20261220-05/plan.md`). For M3: the panel reload note uses singular generic text when several engines run (src/control.py:818-825). Next: milestone 3 (control panel per engine).
- 2026-12-20: milestone 3 complete. P-20261220-06 done: multi-mode `/control` with a row per model (state badge, in-flight, Start/Stop, variant picker), switch settings hidden, reload note names engines; single-mode panel pixel-identical; full suite 1720 passed; review PASS (`artifacts/P-20261220-06/plan.md`). Leftovers for M4: picker blank when a reload removed the running variant; no test that Stop on a removed engine sends DELETE; Lifecycle sub-line says "No model loaded" in multi idle. Next: milestone 4 (P-20261220-07).
- 2026-12-20: P-20261220-07 done: `/stats/json` `running_models` (multi only), overall live rate sums decoding engines, stats page marks every running engine, `[model]` upstream log prefix in multi mode, panel leftovers fixed; single mode output identical to before; full suite 1745 passed; review PASS (`artifacts/P-20261220-07/plan.md`). Next: P-20261220-08 docs.
- 2026-12-20: milestone 4 complete. P-20261220-08 done: multi-engine docs in CONTROL, CLI, ARCHITECTURE, STATISTICS, CONFIGURATION, decision entry, README; 24 claims checked against src, 160 links 0 broken; review PASS (`artifacts/P-20261220-08/plan.md`). Combined check: code unchanged since 5b47cb1, whose full suite passed (1745, `artifacts/P-20261220-07/reviewer-01-full-suite.txt`). Status: ready-to-integrate into master; merge and push need the owner's go-ahead.
- 2026-12-20: integrated into master by fast-forward (P-20261220-09); full suite 1745 passed on master (`artifacts/P-20261220-09/executor-01-full-suite.txt`); master pushed to origin, then local branch roadmap/multi-engine deleted. Roadmap closed.
