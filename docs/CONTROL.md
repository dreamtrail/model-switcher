# Switching and the control panel

When a request may load or replace a running model, and how to inspect and change the running switcher from the browser panel at `/control` or its HTTP API, including config reload without a restart. The config file format is in [CONFIGURATION](CONFIGURATION.md).

By default (single mode) one model runs at a time, and a request may switch it as described below. With `--multi-engine`, several models run at once and you start and stop each one yourself: see [Multi-engine mode](#multi-engine-mode).

## Quick Switching

These rules apply in single mode to requests while [automatic switching](#automatic-switching) is on, and to manual loads. With automatic switching off (the default), a request for a different model than the one loading gets `automatic_switch_disabled` instead.

By default, a request for the model that is already loading joins that load. A request for a different model is refused immediately with HTTP 409 and `error.code: "switch_in_progress"`; it is not queued to trigger another slow load afterward.

Enable quick switching when a newer different-model request should replace the pending target:

```bash
./run.sh --config config.yaml --quick-switch
```

With `--quick-switch`, the latest admitted model wins. Requests for the same target still join one load, while requests made obsolete by a newer target receive HTTP 409 with `error.code: "swap_superseded"`. Supersession interrupts readiness polling only: the obsolete model's process group is stopped before its replacement starts. If the requested model had already been stopped, switching back loads it again.

Process creation failures return HTTP 500 with `error.code: "model_start_failed"`. If an optional shutdown hook fails, or SIGTERM, the existing grace period, and SIGKILL cannot confirm that the old process group exited, switching fails closed with HTTP 503 and `error.code: "process_cleanup_failed"`; no replacement starts until cleanup is confirmed. Graceful cleanup can therefore delay a quick switch by several seconds, but prevents overlapping model servers and GPU-memory contention.

## Control Panel and Runtime API

Open `http://localhost:8080/control` to use the dependency-free control panel on the existing listener. It shows configured, active, and pending models, lifecycle state, in-flight request count, and the three runtime settings. It can load or switch to a model, unload the active model, update settings, and [reload the config file](#reloading-the-config). A [variant model](CONFIGURATION.md#model-variants) shows its name with one button per variant: the loaded variant has a "Loaded" badge, and the active variant (where requests go) has an "Active" badge when it is not loaded; clicking a variant makes it active and loads it. It uses the same look as the statistics dashboard (light and dark theme, status tiles, cards); the header links to `/stats` (the dashboard links back to `/control`). It never displays or edits model commands, assigned ports, process IDs, environment values, or the config path. In [multi-engine mode](#multi-engine-mode) the panel shows one row per model with its own Start or Stop button instead ([panel details](#panel-in-multi-engine-mode)).

> **Network trust warning:** the control API has no authentication or authorization. `X-Model-Switcher-Control: 1` protects browsers against cross-site request forgery; it does **not** prove who the caller is. Binding model-switcher to `0.0.0.0` or another shared interface grants every network-reachable client process-control authority. Use this only on a trusted local network. If the listener is exposed beyond that boundary, put an authenticated service in front of it or do not expose it.

The switcher-local routes are:

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/control` | Browser control panel |
| `GET` | `/api/v1/control/state` | Full runtime state |
| `PUT` | `/api/v1/control/settings` | Replace all three runtime settings |
| `PUT` | `/api/v1/control/model` | Load or switch to one configured model (or variant) |
| `DELETE` | `/api/v1/control/model` | Unload the tracked model |
| `POST` | `/api/v1/control/reload` | Re-read the config file ([details](#reloading-the-config)) |
| `PUT` | `/api/v1/control/engines/{model}` | Multi-engine mode only: start one engine ([details](#engine-endpoints)) |
| `DELETE` | `/api/v1/control/engines/{model}` | Multi-engine mode only: stop one engine |

`/control` and every path at or below `/api/v1/control` are reserved and intentionally shadow matching upstream routes. State responses use `Cache-Control: no-store`. Every mutation requires `X-Model-Switcher-Control: 1`; PUT requests with a body also require `Content-Type: application/json` and a body no larger than 4 KiB (only `PUT /api/v1/control/engines/{model}` may omit the body). DELETE and POST are bodyless. The service emits no CORS permission headers.

Example state:

```json
{
  "models": ["llama-3.1-8b", "mistral-7b", "qwen3.8-27b"],
  "variants": {
    "qwen3.8-27b": {"variants": ["text", "vision"], "default": "text", "active": "text"}
  },
  "active_model": "llama-3.1-8b",
  "pending_model": null,
  "lifecycle": "ready",
  "inflight_requests": 0,
  "settings": {
    "automatic_switch": false,
    "quick_switch": false,
    "idle_timeout_seconds": 1800.0
  },
  "engines": [
    {"model": "llama-3.1-8b", "variant": null, "lifecycle": "ready", "inflight_requests": 0}
  ]
}
```

`models` lists the names clients send. `variants` has one entry per [variant model](CONFIGURATION.md#model-variants) (empty `{}` when there are none). `active_model` and `pending_model` are model ids, so a variant shows as `qwen3.8-27b@text`. `engines` lists the model servers the switcher tracks: in single mode none or one (the running or loading model), in [multi-engine mode](#state-in-multi-engine-mode) one per engine. Each entry has the public `model` name, its `variant` (or `null`), its `lifecycle`, and its `inflight_requests`; it has no port.

The lifecycle vocabulary is `idle`, `loading`, `ready`, `unloading`, `cleanup_failed`, and `shutting_down`. Mutations wait for model readiness or confirmed cleanup and then return the full state document. Loading the already-active healthy model and unloading when no model is tracked are successful no-ops.

Settings updates are complete replacements:

```bash
curl -X PUT http://127.0.0.1:8080/api/v1/control/settings \
  -H 'Content-Type: application/json' \
  -H 'X-Model-Switcher-Control: 1' \
  -d '{"automatic_switch":false,"quick_switch":true,"idle_timeout_seconds":600}'

curl -X PUT http://127.0.0.1:8080/api/v1/control/model \
  -H 'Content-Type: application/json' \
  -H 'X-Model-Switcher-Control: 1' \
  -d '{"model":"mistral-7b"}'

curl -X PUT http://127.0.0.1:8080/api/v1/control/model \
  -H 'Content-Type: application/json' \
  -H 'X-Model-Switcher-Control: 1' \
  -d '{"model":"qwen3.8-27b","variant":"vision"}'

curl -X DELETE http://127.0.0.1:8080/api/v1/control/model \
  -H 'X-Model-Switcher-Control: 1'
```

The model body is `{"model": name}` or, for a variant model, `{"model": name, "variant": variant}`. With `variant`, that variant becomes active in the same step that admits the load, so requests arriving after it go to the new variant (they join its load instead of getting `switch_in_progress`). If the load is refused before it starts (for example 409 `switch_in_progress` without quick switching, or `control_busy`), the active variant does not change. If the load starts and then fails, the new choice stays. The choice is saved for the next start ([remembered variant](CONFIGURATION.md#remembered-variant)). `{"model": name}` alone loads the active variant. An unknown variant returns 404 `unknown_variant`; `variant` on a model without variants returns 400 `model_has_no_variants`; a variant id such as `qwen3.8-27b@vision` in `model` returns 404 `unknown_model`. With quick switching, a pending request for the old variant is superseded (409 `swap_superseded`).

Changing a positive idle timeout restarts the countdown from the update time when a healthy model is idle; zero disables idle unload. Models with [their own `idle_timeout`](CONFIGURATION.md#idle-timeout-per-model) in the config ignore this setting. Cleanup already in progress still finishes. Manual switches and unloads preserve the existing model-change behavior and may interrupt in-flight requests using the previous process; the panel shows the in-flight count but does not drain requests.

All control settings are process-local; a [config reload](#reloading-the-config) does not change them. Restart restores the command-line `--automatic-switch` value (off unless given), the command-line `--quick-switch` value, and the command-line `--idle-timeout` value; no YAML is changed. Variant models are the exception: a restart starts on the last picked variant unless its YAML `default:` changed since or that variant no longer exists ([remembered variant](CONFIGURATION.md#remembered-variant)).

### Automatic switching

The `automatic_switch` setting decides whether a request may replace the model that is running or loading. It exists in single mode only ([multi-engine mode](#multi-engine-mode) never replaces a model on request). It is off at start. Turn it on with `--automatic-switch`, or at runtime with the `/control` checkbox or `PUT /api/v1/control/settings`.

```bash
./run.sh --config config.yaml --automatic-switch
```

With it off (the default):

- **Nothing running or loading** — at start, after an idle or manual unload, after the model process exits, or after a failed load, a request loads its model, the same as with it on. More requests for that model join the load.
- **A model running or loading** — requests for that model and model-less requests go to it. A request for any other model gets HTTP 409 with `error.code: "automatic_switch_disabled"` and changes nothing, also with `--quick-switch`. While a manual switch replaces one model with another, only the incoming model counts.
- "Running" means the process is alive and passed its health check. A model whose process exited, or whose stop failed (lifecycle `cleanup_failed`), is not running, so a request may load a model; after a failed stop the switcher first retries the stop and returns 503 `process_cleanup_failed` if it fails again.

With it on, a request for another model stops the running model and loads the requested one; during a load, the [quick switching](#quick-switching) rules apply.

Model-less requests with no model running get 400 either way. Unknown models remain 404. Manual model controls are not limited by this setting: they still share the same bounded admission, latest-wins quick-switch setting, cleanup, readiness, and shutdown rules. A manual unload returns 409 `control_busy` while a load/switch or another unload is pending. Turning automatic switching off does not cancel work already admitted.

### Reloading the config

Edit the config file, then click **Reload config** on `/control` or call:

```bash
curl -X POST http://127.0.0.1:8080/api/v1/control/reload \
  -H 'X-Model-Switcher-Control: 1'
```

The switcher re-reads the file it was started with (`--config`) and applies models, variants, commands, and shutdown hooks without a restart. The reply is the full state document plus a `reload` summary of model ids:

```json
"reload": {"added": ["gamma"], "removed": ["beta"], "changed": ["alpha"], "running_changed": true}
```

In [multi-engine mode](#multi-engine-mode) the summary also has `running_changed_models`, the sorted ids of the running engines that were changed or removed, for example `"running_changed_models": ["alpha", "beta"]`.

- **New models** are listed in `/v1/models` and can be requested right away.
- **Removed models** get 404 for named requests at once.
- **Changed models** are entries whose `cmd`, `shutdown_cmd`, `shutdown_timeout`, `stop_grace`, or `idle_timeout` changed. They get a new port and, for scripts, a new temp copy; the old copy is never overwritten. If the command starts with a script file, the script's contents count too: editing the script changes the entry even when its config line stays the same.
- **Unchanged models** keep their port, command, and temp copy. The config text and a hash of the script file (when the command starts with one) are compared.
- **The running model is not touched** (`running_changed: true` when it was changed or removed). It keeps its old command, port, hook, and timeouts until it stops; its next start uses the new settings. A removed running model keeps serving model-less requests until you switch or unload it, or the idle timeout stops it. The panel shows a note in both cases. In multi-engine mode this holds for every running engine: each keeps its old settings and port until it stops, a removed one keeps serving until you stop it (named requests for it get 404), and the panel note names the engines.
- **Variants:** the active variant stays active if it still exists, otherwise the entry's `default`. A changed `default:` alone does not switch the active variant, even if that variant was only active because it was the old default; pick the variant on `/control` (or restart) to use the new default. A restart does use the new default, also when you reloaded first: the [remembered variant](CONFIGURATION.md#remembered-variant) keeps the `default:` it started or was picked under.
- **Not reloaded:** command-line flags and the [runtime settings](#control-panel-and-runtime-api) above. The YAML file is only read, never written.

If the file is missing or invalid, nothing changes and the old config keeps working; the reply is 400 `config_invalid` with the error, for example `Config not reloaded: Model 'a' has an empty command` or `Config not reloaded: Invalid YAML in config.yaml: mapping values are not allowed here (line 2, column 4)`. The message names only the config file (not its full path) and never quotes source lines. A reload while a model is loading or unloading (including an idle unload) returns 409 `control_busy` (try again after it finishes); in multi-engine mode that is while any engine is loading or stopping. During shutdown it returns 503 `shutting_down`.

**SIGHUP** does the same reload: `kill -HUP <pid>` re-reads the file and logs `SIGHUP: config reloaded (added 1, removed 0, changed 1)` (in multi-engine mode with affected engines, for example `SIGHUP: config reloaded (added 0, removed 1, changed 1; old settings kept until stopped for running alpha, beta)`), or a warning with the reason when it did not reload (invalid file, or a model is loading or unloading: send it again later). Once the switcher is running it never exits on SIGHUP. During startup (before it logs `Listening on`), SIGHUP still terminates it, as it did before. For systemd, add `ExecReload=/bin/kill -HUP $MAINPID` so `systemctl reload` works; the wrapper must `exec` the switcher ([unit and wrapper](SETUP.md#reload-the-config-with-systemctl)). There is no file-watch trigger.

## Multi-engine mode

Start the switcher with `--multi-engine` to run several models at once, one engine (model server process) per model. You decide which engines run: start and stop them on `/control` or with the [engine endpoints](#engine-endpoints). The switcher does not check whether they fit in GPU memory, and it never stops one model to make room for another. Without the flag (single mode, the default) one model runs at a time and the rules above apply unchanged.

```bash
./run.sh --config config.yaml --multi-engine
```

The log then shows `Multi-engine mode: several models can run at once` after `Listening on`. [Automatic](#automatic-switching) and [quick](#quick-switching) switching are not available: `--multi-engine` together with `--automatic-switch` or `--quick-switch` is a usage error (exit code 2).

### Requests in multi-engine mode

- **Model running:** the request goes to that model's engine. Requests to one engine keep being served while another engine starts or stops.
- **Model loading:** the request waits for that load.
- **Model stopping:** the request gets HTTP 409 `control_busy`.
- **Model stopped:** the request starts it only when no engine is running, loading, or stopping, and none is stuck after a failed stop (`cleanup_failed`). Otherwise it gets HTTP 409 `engine_not_running` with the message `Model <name> is not running; start it on /control or with PUT /api/v1/control/engines/<name>`. So the first request after a quiet period still loads its model, but a second model is only started by you.
- **No `model` field:** the request goes to the only running engine. With none running it gets 400 as in single mode; with several it gets 400 `model_required`.
- **Variant models:** a model runs one variant at a time. Requests go to the active variant, as in single mode. Starting another variant of a model stops that model's running variant first (its hook first); other engines keep running. Starting a variant while another variant of the same model is still loading gets 409 `switch_in_progress`.
- **Idle timeout:** each engine has its own idle timer and in-flight count, so an engine stops after `--idle-timeout` (or its model's [own `idle_timeout`](CONFIGURATION.md#idle-timeout-per-model)) without traffic to it, whatever the other engines do. This includes engines you started on `/control`. An engine that unloaded counts as stopped, so while another engine runs, a request does not start it again (**Model stopped** above).
- **Unknown models** get 404, as in single mode.

### Engine endpoints

`PUT /api/v1/control/engines/{model}` starts the engine of one model and leaves the others running. `{model}` is the public name. The body is empty, or `{"variant": name}` for a [variant model](CONFIGURATION.md#model-variants); the picked variant becomes active and is saved like a pick with `PUT /api/v1/control/model` ([remembered variant](CONFIGURATION.md#remembered-variant)). The reply comes when the engine is ready and is the full state document. Starting an engine that already runs that variant is a successful no-op.

`DELETE /api/v1/control/engines/{model}` stops that engine (bodyless) and returns the full state document. A configured model that is not running is a successful no-op. A running engine whose model was removed by a reload can still be stopped by its name.

```bash
curl -X PUT http://127.0.0.1:8080/api/v1/control/engines/qwen3.8-27b \
  -H 'Content-Type: application/json' \
  -H 'X-Model-Switcher-Control: 1' \
  -d '{"variant":"vision"}'

curl -X DELETE http://127.0.0.1:8080/api/v1/control/engines/qwen3.8-27b \
  -H 'X-Model-Switcher-Control: 1'
```

Errors: an unknown model gets 404 `unknown_model`, an unknown variant 404 `unknown_variant`, and a variant for a model without variants 400 `model_has_no_variants`. Starting another variant while one loads gets 409 `switch_in_progress`; starting an engine that is stopping, or stopping one that is loading or stopping, gets 409 `control_busy`. Any other body gets 400 `invalid_control_request`. Start failures use the same codes as single mode (`model_start_failed`, `swap_timeout`, `process_cleanup_failed`). In single mode both paths return 404 `control_route_not_found`.

The older endpoints still work in multi-engine mode:

- `PUT /api/v1/control/model` starts that engine without stopping the others, the same as `PUT /api/v1/control/engines/{model}`.
- `DELETE /api/v1/control/model` stops the only engine. With several engines it gets 409 `several_engines_running`; stop one with `DELETE /api/v1/control/engines/{model}` instead.
- `PUT /api/v1/control/settings` still needs all three keys, but `automatic_switch` and `quick_switch` must be `false`; `true` gets 400 `setting_not_supported`. The idle timeout applies to every engine whose model has no [own `idle_timeout`](CONFIGURATION.md#idle-timeout-per-model).
- `POST /api/v1/control/reload` works as described in [Reloading the config](#reloading-the-config), with `running_changed_models` in the summary.

### State in multi-engine mode

`GET /api/v1/control/state` adds `"multi_engine": true` (the key is absent in single mode). `engines` has one entry per engine, for example:

```json
"engines": [
  {"model": "llama-3.1-8b", "variant": null, "lifecycle": "ready", "inflight_requests": 2},
  {"model": "qwen3.8-27b", "variant": "vision", "lifecycle": "loading", "inflight_requests": 0}
]
```

A stopped model has no entry. The scalar keys describe the engine when exactly one exists. With none, `lifecycle` is `idle` and `active_model` and `pending_model` are `null`. With several, `active_model` and `pending_model` are `null`, `inflight_requests` is the total, and `lifecycle` is the first of `shutting_down`, `unloading`, `loading`, `ready`, `cleanup_failed`, `idle` that any engine has.

An engine whose process exited on its own (crashed) is not counted: it has no `engines` entry, does not count as "the only engine" for model-less requests or `DELETE /api/v1/control/model`, and does not block a request from starting a model. It is cleaned up, and its shutdown hook runs, when it is started again, when you stop it with `DELETE /api/v1/control/engines/{model}`, when `DELETE /api/v1/control/model` runs with no other engine, or at shutdown.

### Panel in multi-engine mode

`/control` shows four tiles: Lifecycle ("No engine running" when idle), **Running engines** (how many are ready), **Loading** (how many are starting), and In-flight requests. The Models card has one row per model: its name, a variant picker for a variant model, a state badge (Stopped, Loading, Ready, Stopping, Cleanup failed, or Shutting down), its in-flight count, and a Start or Stop button. On a phone-width screen (up to 34rem, about 544px) the badge for Stopped, Loading, Ready, and Stopping shows only its colored dot, and a long variant name is cut short in the picker, so the button stays in view; screen readers still read the state word. Only the row of a busy engine is locked. The running variant stays fixed in its row until you stop it. A running engine whose model was removed by a reload keeps its row, so you can stop it. The Unload button and the automatic and quick switch checkboxes are hidden; the idle timeout and **Reload config** stay. Stats for every running engine are on `/stats` ([statistics in multi-engine mode](STATISTICS.md#multi-engine-mode)).

### Differences from single mode

- A client that disconnects while waiting for a start does not cancel it. The engine finishes loading and then stops after the idle timeout, or when you stop it.
- There is no limit on requests waiting for a start. Single mode lets 10 requests wait during a swap and answers more with 503 `Swap in progress, try again shortly`.
- `control_busy` is per engine: starting or stopping one engine is never refused because another engine is loading or stopping. A config reload is still refused while any engine is loading or stopping.
- Shutdown stops every engine in parallel ([shutdown](ARCHITECTURE.md#shutdown)).

Why the mode works this way: [decision record](decisions/runtime.md#p-20261220-02--multi-engine-mode).
