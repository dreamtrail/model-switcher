# Backend and Runtime Decisions

Complete recent backend, proxy, lifecycle, and configuration decision records, in their original relative order. Earlier definitions remain in the archive.

Return to the [decision index](../DECISIONS.md), or read the [earlier architecture and switching decisions](archive.md).

## P-20260927-01 — TabbyAPI Compatibility

### Backend Integration
- **Reuse the generic foreground-command contract** — TabbyAPI (theroyallab/tabbyAPI, ExLlamaV3) at master commit `816c321` accepts `--host`, `--port`, `--model-dir`, `--model-name`, and `--disable-auth` on the command line (overriding `config.yml`), opens its port only after the startup model has loaded, reports readiness on a public `GET /health`, serves OpenAI-compatible HTTP/SSE, and stops on SIGTERM. No backend adapter, dependency, registry, config field, alias, or request-body rewrite is needed.
- **Launch `main.py` from the TabbyAPI folder** — `config.yml`, `api_tokens.yml`, and `logs/` are relative to the working directory and commands run without a shell, so the recipe uses `bash -c "cd <tabbyAPI> && exec venv/bin/python main.py ..."`. `start.sh` / `start.py` may install packages or prompt, and `--config` drops the other command-line flags (including the assigned port), so neither is used. `TABBY_LOG_CONSOLE_WIDTH` stops 80-column wrapping when output is piped; multi-line messages such as tracebacks still emit indented continuation lines, logged as info.
- **Config key equals the model folder name** — TabbyAPI names the loaded model after the `--model-name` folder and ignores the request `model` while inline model loading is off (the default, which stays off). Model IDs are forwarded unchanged.

### Two Small Generic Changes
- **Recognize TabbyAPI log levels** — loguru/rich lines look like `HH:MM:SS.mmm LEVEL:    message` (time prefix optional with `--log-timestamps false`). A case-sensitive pattern for `TRACE|DEBUG|INFO|SUCCESS|WARNING|ERROR|CRITICAL` followed by `:` runs after the NInfer pattern and before the generic one: WARNING maps to warning, ERROR/CRITICAL to error, the rest to info. The generic pattern did not accept the time prefix or know `SUCCESS`/`DEBUG`/`TRACE`; existing llama.cpp, vLLM, and NInfer classifications are unchanged.
- **Prefill progress is not the first token** — with `return_progress` (llama.cpp extension, also in TabbyAPI), prefill emits chunks with an empty delta or text and a top-level `prompt_progress`. Such an event, when it carries no generated output, no longer marks the first token, so time to first token and live busy time start at the first generated text. Usage on any event is still applied, and every other event keeps its existing first-token rule.

### Authentication
- **Keep auth off in the example** — user decision 2026-09-27: TabbyAPI has no flag or environment variable for a pre-set key (keys come only from `api_tokens.yml`), so the recipe uses `--disable-auth true`. Every caller that reaches the switcher then acts as a TabbyAPI admin; README states this risk.
- **Document the key-file option** — users who want auth drop the flag and write their own `api_key` / `admin_key` into `api_tokens.yml`. Clients send `x-api-key` or `Authorization: Bearer`, which the switcher already forwards unchanged; `/health` needs no key, so readiness is unaffected.

### Verification Trade-off
- **Use deterministic loopback fakes pinned to `816c321`** — tests shape readiness, `\r\n` SSE framing, `: ping` comments, the non-empty-choices usage chunk with timings, prefill progress chunks, log lines, and auth headers from the pinned sources and run the real config, health, switcher, process, and proxy paths without installing TabbyAPI, downloading models, or using a GPU. README documents a manual smoke check on real hardware.

## P-20260929-06 — Client disconnect handling

### Why
- The client path runs through three userspace relays; each one ACKs and buffers on its own, so a frozen client stays invisible to the switcher until every buffer fills (or never). A write deadline or `TCP_USER_TIMEOUT` cannot detect it, and a duration cap was declined because long operations would be cut. No new flag, deadline, ping, or cap.

### What
- **Clean stop** — a client write that fails (`OSError`, incl. aiohttp "Cannot write to closing transport" / "Connection lost") ends the stream loop at once; the response is never written again (no SSE error frame, no `write_eof`). Leaving the upstream `async with` closes the upstream request, so the engine sees the disconnect. One warning line: `Client disconnected during stream (N bytes sent)`.
- **No replacement 502 after `prepare()`** — the prepared stream is always returned; the `(pre-prepare)` log label and 502 JSON happen only before `prepare()`.
- **Upstream failures unchanged** — upstream read errors still log `Stream proxy error`, set `stream_error`, and send the SSE error frame; if that frame cannot be written, it counts as a client disconnect and is suppressed. Other `write_eof` connection errors are suppressed.
- **Own error kind** — `client_disconnect` (checked before `stream_error`), per model and global.

## P-20261005-01 — Strata Compatibility

### Backend Integration
- **Reuse the generic foreground-command contract** — Strata (Niko1221/Strata) at commit `6f32ec0` runs a stdlib Python HTTP front end, `serve/server.py`, over a C++/CUDA engine. It takes `--port`, binds `127.0.0.1` by default, opens its port only after the model has loaded, and stops on SIGTERM. No backend adapter, dependency, registry, config field, or request-body rewrite is added.
- **Launch from the repo root with `--engine strata`** — the default engine is `mock` (fake replies), and Strata's own `run-<model>.sh` starts from the repo root with a relative `--config`. Commands run without a shell, so the recipe uses `env -C <Strata> python serve/server.py --engine strata --config strata-<model>.json --port ${PORT}`.
- **Any model name** — Strata serves one model and answers any request `model`; the switcher's own routing picks the model, and model IDs are forwarded unchanged.
- **Leave Strata's lazy load and idle unload off** — they duplicate the switcher's job and make `/health` report `"loaded": false`.

### Host Rewrite
- **Problem** — without an API key Strata answers 403 to a `Host` header that is a DNS name other than `localhost` (DNS-rebinding guard). The switcher forwarded the client's `Host`, so a client using `http://dgx1:8080` was refused.
- **Choice** — user decision 2026-10-05: drop `Host` from forwarded request headers for every backend, so aiohttp sends the upstream address (`127.0.0.1:<port>`), the same as nginx's default `proxy_pass`. The alternative, setting `STRATA_ALLOWED_HOSTS=*` in the recipe, was not chosen: it needs a per-backend workaround and turns the guard off.
- **Impact** — backends no longer see the client's host name. No switcher code used the forwarded `Host`; other request headers (auth, content type, custom) are still forwarded unchanged.

### Readiness and Output
- **`"loaded": false` is still loading** — a 200 `/health` JSON object with `"loaded": false` keeps the poll going regardless of `status`; `true`, an absent key, or a non-boolean value keeps the generic HTTP 200 readiness behavior.
- **Stream and stats need no change** — Strata ignores `stream_options` and always puts usage (with `cached_tokens`) and llama.cpp-style `timings` on the final chunk that also has `finish_reason`; the existing parsers read both, and `null` `*_per_second` values are ignored.
- **Log levels** — Strata prints plain lines starting `[strata] ` with no level field. For those lines only, an upper-case `WARNING`/`WARN` word means warning and `ERROR`/`FATAL`/`CRITICAL` means error (error wins if both appear); the rest is info. Lower-case "error" in message text stays info. Other lines keep the existing NInfer, TabbyAPI, and generic rules.
- **Stop grace not changed** — Strata may need more than the 3 s grace to free memory cleanly before SIGKILL. A per-model grace period is out of scope; the `shutdown_cmd` hook can stop it more slowly.

### Verification Trade-off
- **Use deterministic loopback fakes pinned to `6f32ec0`** — a stdlib HTTP/1.0 fake launched through the documented `env -C` recipe covers port-after-load, `/health`, the Host guard, JSON and SSE (`: keep-alive`, `reasoning_content`, final usage + `timings`, `[DONE]`), the `/v1/completions` 404, and `[strata] ` log lines, through the real config, health, switcher, process, and proxy paths without installing Strata, downloading models, or using a GPU. Real-hardware behavior (load time, memory release on stop) is not verified; README documents a manual smoke check.

## P-20261005-04 — TensorFold Compatibility

### Backend Integration
- **Reuse the generic foreground-command contract** — TensorFold (ashhart/TensorFold) at commit `609ca419` (release 0.6.5) runs `tensorfold serve MODEL --host H --port N --name ID`, opens its port only after the model has loaded, answers `/health` with 200 `{"status": "ok", ...}`, and stops on SIGTERM. No backend adapter, dependency, registry, config field, or health/proxy change is added; the `model` field is not enforced, so model IDs are forwarded unchanged.
- **Recipe uses `bash -c "PYTHONUNBUFFERED=1 exec tensorfold serve ..."`** — TensorFold prints request lines without flushing, so on a pipe they would arrive late. The switcher runs commands without a shell, so setting the variable needs a wrapper (`env PYTHONUNBUFFERED=1 tensorfold serve ...` works too); `exec` keeps one process, so SIGTERM reaches TensorFold as the switcher's direct child. `--no-update-check` skips the startup network check. Two-machine `--tp 2` does not fit the one-process model and is not supported.

### Prompt and Generation Speed
- **Prompt time from the `tensorfold` object** — TensorFold sends no llama.cpp `timings`. A top-level `tensorfold` object on the non-stream body and on the stream's finish chunk (usage follows in its own chunk with `include_usage`) carries `prefill_seconds` (MLX) or `prefill_s` (CUDA), both in seconds. It fills the same slot as TabbyAPI's `usage.prompt_time`, with the same rules: tokens are `prompt − cached`, an unknown cached count follows the `cache_learned` rule, and `timings.prompt_n/prompt_ms` still wins. Zero, negative, non-number, and `null` values are ignored; `prefill_seconds` is tried before `prefill_s`. On MLX the time starts at submission, so it includes TensorFold's own queue wait under concurrent load.
- **No server decode time** — `tokens_per_second` and `seconds` are not used: their exact span (queue time included or not) is unverified. Generation speed uses the switcher's own stream timing; non-streaming generation is not timed.

### Logs and Stopping
- **Log levels by the message's first word** — TensorFold prints plain lines starting `[tensorfold] ` with no level field. For those lines only, a message that starts with `warning:` means warning and one that starts with `error:`, `request error:`, or `stream error:` means error (any case); the rest is info. Later words do not count, so `... failed:` lines stay info. `stream error:` (MLX failed stream, TensorFold `server/http.py:433`) was added by user directive (P-20261006-01). Other lines keep the existing Strata, NInfer, TabbyAPI, and generic rules.
- **Stop grace not changed** — on MLX, TensorFold saves conversation checkpoints on stop (its own timeout is up to 120 s), so the 3 s grace may SIGKILL it first. Only cached checkpoints are lost, not replies. A per-model grace period is out of scope (shared follow-up with Strata, P-20261005-02); the `shutdown_cmd` hook can stop it more slowly.

### Verification Trade-off
- **Use a deterministic loopback fake pinned to `609ca419`** — a stdlib HTTP/1.1 fake installed as `tensorfold` on `PATH` and launched through the unmodified `config.example.yaml` recipe covers port-after-load, `/health`, JSON and SSE (finish chunk with `tensorfold`, separate usage chunk, `[DONE]`), a 500 with `request error:` and a stderr traceback, `PYTHONUNBUFFERED` reaching the server, log levels, and a clean SIGTERM stop, through the real config, health, switcher, process, and proxy paths. TensorFold is not installed, no model is downloaded, and no GPU is used; real-hardware behavior (load and download time, stop time, CUDA stats keys) is not verified, and README documents a manual check.

## P-20261013-01 — Model variants

### Config Shape
- **One entry, several launch variants** — user decision 2026-10-13 (option A): a top-level entry may have `variants:` (name -> command string or mapping with `cmd`, `shutdown_cmd`, `shutdown_timeout`) and an optional `default` (first variant if omitted). Plain entries are unchanged, and automatic switching between different names is kept.
- **Each variant is its own model internally** — `load_config` expands a variant to a `ModelConfig` with the id `name@variant`, so it has its own command, port, and shutdown hook (user decision: hooks per variant, because variants may use different servers). `Config.variants` holds, per public name, the variant names, `default`, and the runtime `active` choice. Everything below the entry points (quick switch, idle release, swaps, hooks, stats) works on the id unchanged.
- **Strict validation for the new syntax** — `@` is rejected in model and variant names so ids cannot collide; `variants` must be a non-empty mapping; `default` must name a variant; `cmd`/`shutdown_*` or unknown keys beside `variants`, and unknown keys inside a variant mapping, are errors. Plain mappings still ignore unknown keys, as before.

### Routing
- **Resolve once at the entry points** — `Config.resolve` maps a public name to the active variant id in `handle_request` (before the 404 check) and in `control_load_model`. Internal ids are not public: a client sending `name@variant` gets 404, and that rejection is counted only globally so it does not add an error to the real variant's stats row. `/v1/models` lists public names only. The request body is forwarded unchanged, so each variant's server must serve the public name.
- **Choice and admission in one synchronous step** — `PUT /api/v1/control/model` with `{"model", "variant"}` sets the active variant inside the admission step of `_acquire_model` (an `on_admit` callback with no await before it). Requests that arrive afterwards resolve to the new variant and join its load. If admission refuses the load (`switch_in_progress`, `queue_full`, `control_busy`, `shutting_down`), the choice does not change, so a refused switch leaves routing as it was. If the load is admitted and then fails, the choice stays: it is what the user picked. New error kinds: 404 `unknown_variant`, 400 `model_has_no_variants`.
- **State** — `models` stays the public names; `active_model`/`pending_model` are ids (they match stats rows); new key `variants`. The control page shows one button per variant with "Loaded" and "Active" badges.

### Persistence and Stats
- **In memory only (superseded)** — at first the chosen variant was not saved and a restart started on `default`. Since [P-20261013-02](#p-20261013-02--remember-the-chosen-variant-across-restarts) a restart starts on the last picked variant unless the YAML changed.
- **One stats row per variant** — user decision: rows are keyed by id (`qwen3.8-27b@vision`); no stats code changed.

### Script Temp Copies
- **Temp copy name includes the model id** — the copy of a startup script was named `{script}-{pid}`, so two entries using the same script overwrote each other's copy (wrong port). Variants make sharing a script likely, so the name is now `{script}-{sanitized id}-{hash of id}-{pid}`; the hash keeps ids that sanitize to the same text apart.

### Verification Trade-off
- **Fake and real local servers, no real backends** — routing, control API, atomicity, and stats are tested through the real Swapper with in-process upstreams and faked process start/stop (`tests/test_variants_routing.py`); one test runs real processes from a shared script with per-variant hooks through the real config, port rewrite, process, health, proxy, and control paths (`tests/test_variants_e2e.py`). Real model servers were not run.

## P-20261013-02 — Remember the chosen variant across restarts

### Storage
- **JSON state file next to the config** — user decision 2026-11-16: `<config stem>.state.json` (`config.yaml` → `config.state.json`), holding per variant model the active variant and the YAML `default:` it was started or picked under. The YAML is never rewritten and there is no new CLI flag. Written atomically (temp file in the same folder, then rename) on a pick and after a reload that changes it, only when the content changes; no file is created while every model is still on the default it started under. Code: `src/variant_state.py`; user docs: [remembered variant](../CONFIGURATION.md#remembered-variant).
- **Failures never stop the switcher** — a missing file is normal; an unreadable or invalid file is a warning and all models start on their YAML default; a failed write is a warning and the switch goes ahead.

### Conflict Rule
- **YAML edit wins** — user decision 2026-11-16: at start a saved variant applies only if it still exists and the entry's `default:` equals the saved one; otherwise the YAML default is used and the log says why. A saved variant that became the new default simply starts, without an "ignored" message.
- **Reload does not refresh the recorded default** — a reload still keeps the in-memory active variant when `default:` changes (P-20261013-04). That variant keeps the `default:` it started or was picked under, so the edit still wins at the next restart. Recording the new default instead would let a variant nobody picked survive the edit (found in review).

### Verification Trade-off
- **Real restart, fake model servers** — `tests/test_variant_state_e2e.py` restarts the real `python -m src` process with small HTTP servers as models; rule branches and the reload interaction are tested on real files with faked processes (`tests/test_variant_state.py`). Not run on dgx1.

## P-20261013-04 — Reload config without restart

### Trigger
- **Control API and panel button first** — user decision 2026-10-13: `POST /api/v1/control/reload` (no body, needs `X-Model-Switcher-Control: 1`) and a Reload config button on `/control`. No file watching. SIGHUP was left unhandled at first and is handled since P-20261013-07.
- **Same file as startup** — the CLI keeps the absolute `--config` path on the swapper (set after construction so test fakes keep their constructor). A swapper without a path answers `config_invalid`.

### What Changes
- **Compare raw specs, keep unchanged entries** — `ModelConfig.spec` (new last field) holds the config text of `cmd`, `shutdown_cmd`, and `shutdown_timeout` before port rewriting. An entry whose spec is the same keeps its old `ModelConfig` object: same port, rewritten command, and temp script. Entries built in code have no spec and always count as changed. Script file contents are added to the comparison by P-20261013-07.
- **New and changed entries get fresh ports and temp copies** — ports are picked clear of kept entries, of each other, and of the running process. Temp copies made by a reload carry an `r<N>` generation in the name, so a copy that a running process may still read is never overwritten. Old copies stay until shutdown removes the temp dir.
- **Variant choice carried over** — the active variant stays if it still exists, else the entry's `default`. The switcher does not record whether the active variant was picked or only the default, so a changed `default:` does not move it (review m2; kept as is, documented in README). Runtime settings are not in the YAML and are not touched.
- **One synchronous swap** — the reload is a sync method: parse, build, then assign `self.config` with no await in between. It is refused with 409 `control_busy` while `_swapping` or a stop-only operation (unload, idle) is in progress, and with 503 `shutting_down` during shutdown. A missing or invalid file (including YAML syntax errors, non-string `cmd` values, and unreadable scripts) keeps the old config and returns 400 `config_invalid` with a one-line message of at most 300 characters.
- **Error messages hide paths and file text** — the panel must not show the config path or model commands, so reload errors name only the config file's base name, and YAML errors keep the problem and line/column but drop PyYAML's quoted source snippet (review m3). Startup errors on the console keep the full text.
- **`cmd` must be a string** — `load_config` now rejects a non-string `cmd` (for example `cmd: 123` or a list) with a `ValueError`; before, it raised `TypeError`/`AttributeError`, which gave HTTP 500 on reload and a traceback at startup (review M1). A blank `cmd:` is still "empty command".

### Running Model
- **Keep it running unchanged** — user decision 2026-10-13. The process uses its handle (port, hook copied at spawn), not the config, so a changed entry keeps its old settings until its next start; a removed entry keeps serving model-less and in-flight requests until a switch, unload, or idle release, while named requests get 404. The summary flag `running_changed` tells the panel to show a note.
- **No config lookups after awaits** — `_ensure_model` resolves the `ModelConfig` once and passes it to `_start_tracked`, which no longer looks it up again after the previous model's stop. A reload cannot run during a swap today, so this is a defensive fix: before it, a lookup that failed after an await would raise outside `_acquire_model`'s handled exceptions and leave `_swapping` stuck.

### Stats and Persistence
- **Stats untouched** — removed models keep their history rows. The YAML file is only read, never written.

### Verification Trade-off
- **Fake and real local servers** — refusals, change detection, ports, temp copies, variants, and the API are tested with faked process start/stop (`tests/test_config_reload.py`, `tests/test_config_reload_scripts.py`); one test runs real servers from a shared script through add, change, remove, and invalid reloads (`tests/test_config_reload_e2e.py`). The panel script is run in Node with a fake DOM. Real model servers and a real browser were not used.

## P-20261013-07 — Variant and reload minors, SIGHUP reload

User approved the plan 2026-10-13 (IDs P-20261013-03, -06, -05, in that order).

### Config Validation
- **Names must be strings** — `load_config` rejects a model or variant name that YAML read as a number, boolean, or null (`123:`, `yes:`, `~:`) with a `ValueError` that says to put quotes around the name. Before, a numeric name loaded and then broke the reload log line and temp script name (HTTP 500). The same error is now a 400 `config_invalid` on reload and a one-line `Config error` at startup. The message shows the value with its type (`123 (int)`, `2024-01-01 (date)`, `null`), and the `default` mismatch message quotes strings, so `default: 1` against a variant `'1'` reads `default 1 (int) is not one of its variants: '1'`.
- **`default` needs `variants`** — an entry with `default` but no `variants` (a typo such as `variant:`) is an error instead of a plain entry that silently ignores `default`. Other unknown keys in a plain mapping are still ignored, as before.

### Reload
- **Script contents are part of the change check** — `ModelConfig.spec` has a fourth item: a SHA-256 of the script file when the first token of `cmd` is an existing file (`port_rewrite.script_fingerprint`), else None. The check does not look at `${PORT}`, because the loader fills it in before the startup copy step, so such an entry is a script copy too. To give a changed or new script entry the same result after a reload, the reload now fills in `${PORT}` with the new port before the copy step (only when the first token is a file; other commands keep the raw `${PORT}`, which is substituted later). Before, a reload kept the raw placeholder and ran the original script in place. Editing a script with the same config line now counts as `changed`: new port, new temp copy, used by the next start; the running process keeps its old copy. A script that cannot be read gets a marker hash, so loading still works; the entry then counts as changed and the copy step returns `config_invalid` (old config kept). This replaces the earlier "script edits need a restart" limit. A script used only through `shutdown_cmd` is not tracked.
- **Reload counter moves on success only** — the `r<N>` generation in temp copy names advances when the new config is assigned. A failed attempt may leave unused copies; the next attempt reuses the name and overwrites them (they were never in use).
- **Port test uses fixed ports** — the running model and the kept model get distinct fixed ports, so the test fails if either reservation is missing (checked in a temp copy: without the running-port reservation it fails).

### SIGHUP
- **SIGHUP runs the same reload as the API** — `src/cli.py` registers SIGHUP next to SIGINT/SIGTERM (skipped where `add_signal_handler` or `SIGHUP` is unavailable) and calls `Swapper.control_reload_config`. Success is logged at info with counts, an invalid config at warning with the reason, `control_busy` at warning ("send SIGHUP again"), and shutdown at info. A busy reload is not retried or queued: a retry loop would hide that a model is loading, and the user can send the signal again. Any unexpected error is logged and swallowed. Once the handler is registered, SIGHUP never exits the switcher, and after a shutdown signal it is ignored. A SIGHUP that arrives earlier (config load and swapper setup, before `Listening on`) still terminates the process, because the handler is registered with the other signals just before the server starts; moving it earlier was not worth the risk of reloading a half-built swapper.
- **systemd** — `ExecReload=/bin/kill -HUP $MAINPID` in the unit shown in `docs/SETUP.md`; the wrapper must `exec` the switcher so `$MAINPID` is the switcher. A bash wrapper without `exec` is killed by SIGHUP, so systemd sees the service exit (restart under `Restart=on-failure`: inferred, not tested).
- **No new trigger beyond SIGHUP** — file watching is still not added.

### Verification Trade-off
- **Real process for SIGHUP** — `tests/test_cli_sighup_e2e.py` starts `python -m src` with a real shell-script model server, edits the config, sends SIGHUP (valid, invalid, valid again), and ends with SIGTERM. Unit tests in `tests/test_cli.py` cover the handler wiring with a fake swapper. No systemd run was done.

## P-20261013-10 — Programs given by path

User approved the plan 2026-10-13. Fixes TODO P-20261013-08.

### Script Detection
- **Script mode needs a text file** — a command whose first word is an existing file used to count as a script, so `/opt/llama/llama-server --model m.gguf` made startup crash with `UnicodeDecodeError` (and a reload answer `config_invalid`). `port_rewrite._is_text_script` is now the one check behind `rewrite_command`, `is_script_command`, and `script_fingerprint`. Text means valid UTF-8 with no NUL bytes. Any other file is a program: its port flags are replaced or `--port <N>` is appended, with no temp copy, and its fingerprint is None. Commands on `PATH` were never affected.
- **Chunked read, early exit** — the file is read in 64 KiB chunks and the check stops at the first NUL byte or bad UTF-8, so a large binary is not read in full. An empty file counts as text.
- **Unreadable stays a script** — a file that cannot be opened (permissions) still counts as a script, so the copy step reports `Permission denied` as before (`config_invalid` on reload).
- **Edits that change the kind** — turning a script into a binary (or back) changes its fingerprint, so a reload marks the entry `changed`. Editing a binary alone is not tracked, like any program on `PATH`.
- **Existing tests changed** — three reload tests used a non-UTF-8 file as the "unreadable script" or "unreadable content"; that file is now a program, so they use a mode 0 text file instead (skipped when the user can still read it, such as root).

### Out of Scope
- **Doubled port flag** — a `${PORT}` command with a `--port` flag still gets the flag twice at startup (P-20261013-09); not changed here.

### Verification Trade-off
- **Real interpreter as the binary** — `tests/test_config_reload_e2e.py` starts a real HTTP server with `sys.executable` given by absolute path, calls it, and reloads. The unit tests use small fake binaries (NUL bytes, invalid UTF-8, bad bytes after the first chunk). Real model servers such as `llama-server` were not run.

## P-20261027-01 — Splash Compatibility

User asked for Splash support on 2026-10-27; the plan was restated in chat and the stop-grace choice was made with the user (below).

### Backend Integration
- **Reuse the generic foreground-command contract** — Splash (incoai/splash) at commit `39a9738` (release 1.4.1) runs `splash serve --model OWNER/REPO [--model-dir PATH] --port N`, binds `127.0.0.1` by default, listens only after the engine is ready, answers `/health` with 200 `{"status": "ok"}`, and stops on SIGTERM. No backend adapter, dependency, health change, or proxy change is added. It runs only on Apple M3 or newer with macOS 26.4+, so it was not run here.
- **Recipe aliases the config key** — Splash answers 404 `model_not_found` to a request `model` that is not its `--model` name or a `--served-model-name` alias, and the switcher forwards the body unchanged. The recipe adds `--served-model-name <config key>` and uses `--model-dir` so a start does not download the model.
- **Idle release left to the user** — Splash's own `--idle-release` (default 10m) frees the weights but keeps the process and `/health` at 200; the next request reloads them. It does not conflict with the switcher's `--idle-timeout`, which stops the process, so README explains both and suggests `--idle-release off` for one policy. Not verified on real hardware.

### Prompt and Generation Speed
- **Processed counts from `metrics`** — Splash's `timings` look like llama.cpp's, but `timings.prompt_n` is the whole prompt (cached tokens included) and `timings.predicted_n` includes the first emission, which `timings.predicted_ms` does not cover. Splash's own counts for those intervals are `metrics.prefill.tokens` and `metrics.decode.tokens`. When present, they replace `prompt_n` and `predicted_n` as the token counts for `prompt_ms` and `predicted_ms`. Without the change a cache hit made prompt speed many times too high.
- **Combine across events for these two counts only** — `timings` arrive on the stream's finish chunk and `metrics` in the later `include_usage` chunk, so the counts are stored on their own and joined at selection. The rule that a `prompt_n`/`prompt_ms` or `predicted_n`/`predicted_ms` pair comes from one event is unchanged, and so is vLLM's `metrics.time_to_first_token_ms` / `generation_time_ms` handling (the new counts are used only with a `timings` pair). A count of 0 falls through like `prompt_n` 0.

### Logs
- **Levels from the event word** — Splash prints `HH:MM:SS <event> · <details>`. Events `Error`, `Engine failed`, `Engine restart failed`, and `Engine stopped` mean error; `Warning` and `Refused` mean warning. Other Splash lines fall through to the existing rules, which leave them info. The match needs the time, the exact event, and ` ·`, so other backends' lines (TabbyAPI `HH:MM:SS.mmm LEVEL:`, llama.cpp, vLLM, NInfer, Strata, TensorFold) are classified as before. The native runtime's `error: ...` exit lines already matched the generic rule. `Template error ·` (a request whose chat template failed, answered 400) stays info.

### Stop Grace
- **Per-model `stop_grace`** — after SIGTERM, Splash's runtime waits up to 15 s for the native engine (cache flush budget 6 s); the global 3 s wait would SIGKILL it partway. Options were raising the global wait for every backend or a per-model setting. User decision 2026-10-27: "Per-model setting". New optional config field `stop_grace` (seconds, positive finite number, not a boolean; allowed in a mapping entry or a variant, not next to `variants`; no `shutdown_cmd` needed). Unset means `GRACE_PERIOD` (3 s), read at stop time.
- **Carried on the process handle** — the value is copied to the handle at spawn, like `shutdown_cmd`, so a reload does not change the wait of a running model. `stop_grace` is part of the reload spec, so a changed value marks the entry changed. Recipe value: `stop_grace: 20`. The wait ends when the process group is gone, so it costs time only on a slow stop.

### Verification Trade-off
- **Use a deterministic loopback fake pinned to `39a9738`** — a stdlib HTTP/1.1 fake installed as `splash` on `PATH` and launched through the unmodified `config.example.yaml` recipe covers bind-then-listen readiness, `/health`, alias acceptance, the Host check, an `Origin` refusal, JSON and SSE (keepalive comment, `prompt_progress`, empty keepalive chunk, finish chunk with `timings`, usage chunk with `metrics`, `[DONE]`), cache-hit prompt speed, decode speed, log levels, and a 1 s engine close that finishes only because of `stop_grace` (and is killed without it). Splash is not installed, no model is downloaded, and no Mac is used; real-hardware behavior (load, idle release, stop time) is not verified, and README documents a manual check.

## P-20261028-03 — Automatic switching off by default

User decision 2026-10-28: "let automatic_switch be off by default". Two follow-up choices were made with the user: "Load it" when nothing is loaded, and "CLI flag, off".

### Default and Flag
- **Start with automatic switching off** — a request no longer swaps away a running model unless the user turns it on. This replaces "restart restores automatic switching to enabled" in [P-20260923-01](archive.md#p-20260923-01--same-listener-control-panel-and-runtime-api) and [P-20261013-04](#p-20261013-04--reload-config-without-restart); those records stay as history.
- **`--automatic-switch` turns it on at start** — a `store_true` flag passed to `Swapper(automatic_switch=...)`, like `--quick-switch`. The `/control` checkbox and `PUT /api/v1/control/settings` still change it at runtime, and a restart restores the flag value. No config YAML field and no API shape change.

### When a Request May Load
- **Load when nothing is running or loading** — with the setting off, a request may still load its model at start, after an idle or manual unload, after the process exits, or after a failed load. Before this change the same setting refused those loads too, which made "off" unusable as a default.
- **Exact gate** — an automatic (inference) request is refused with 409 `automatic_switch_disabled` when the setting is off and either a load is in progress (`_swapping`) with a target (`_desired_model`) other than the requested model, or no load is in progress and `active_model` (a live process that passed its health check) is another model. A dead process or a retained handle after a failed stop is not running, so the request owns a load, which first retries the stop. Shutdown and stop-only `control_busy` keep their earlier precedence; unknown models stay 404 before admission.
- **Joining is allowed** — a request for the model being loaded joins that load. The old gate refused it because the model was not yet active.
- **A different-model request during a load gets `automatic_switch_disabled`** — not `switch_in_progress`, and with `--quick-switch` it does not supersede the load. This also holds during a manual switch from A to B: a request for A is refused, where the old gate let it pass and, with quick switching, supersede the manual load.
- **Unchanged** — with the setting on, admission is as before. Model-less requests go to a running model and get 400 when none runs, either way. Manual loads are not gated.

### Verification Trade-off
- **Real processes for the policy** — `tests/test_automatic_switch_default.py` starts small real HTTP servers through the real config loader, port rewriting, process start/stop, health checks, Swapper, proxy, and control API. It covers load from empty, refusal while another model runs, manual switch and unload, a SIGKILLed process, idle unload, joining a gated load, a timed-out load, and the setting turned on. The failed-stop retry uses a faked stop (`tests/test_control_lifecycle_policy.py`). No real model servers were run.
- **Existing tests changed on purpose** — tests that check switching away from a running model, or quick-switch supersession by requests, now pass `automatic_switch=True`. Tests that pinned the default state now expect `false`. One test that expected a join to be refused now expects it to succeed and a different model to be refused.

## P-20261219-01 — Basalt Compatibility

User asked for Basalt support on 2026-12-19 and chose a generic recipe pinned to release `v0.9.0`; the plan was restated in chat.

### Backend Integration
- **Reuse the generic foreground-command contract** — Basalt (jesdga95/basalt) at release `v0.9.0` (tag `e013a79`) runs `bin/basalt serve MODEL.basalt [server args...]`: the C++ launcher checks the machine and `execvp`s the Python server in the same process, which binds `127.0.0.1`, takes `--port`, and stops on SIGTERM. No backend adapter, dependency, health change, prefill/decode change, or proxy change is added. It runs only on NVIDIA Blackwell GPUs, so it was not run here.
- **Readiness through the existing `"loaded"` rule** — `/health` answers 503 `starting` while the server registers the model, then 200 with `"loaded": false` while the weights load, then `"loaded": true`. The rule added for Strata (a 200 with `"loaded": false` is not ready) already covers this, so no health code changed.
- **Recipe names the model on the command line** — `--alias <config key>` makes replies and `/v1/models` report the key. Basalt serves any request `model` when it has one model, so the alias is for consistent names, not routing. `--config` is not used: it refuses `--model`/`--alias` and can list several models for Basalt's own router, while the switcher runs one model per process.

### Prompt and Generation Speed
- **Existing `timings` path** — Basalt's `request_timings` uses llama.cpp's names: `prompt_n` is the prompt minus `cache_n`, and `predicted_ms` is the engine's decode time (Basalt's docs call it `decode_ms`; the code sends `predicted_ms`). They sit on the stream's finish chunk and the non-stream body, so the `timings.prompt_n / prompt_ms` and `predicted_n / predicted_ms` pairs give server-timed speeds as they are. With `include_usage`, the finish chunk's `usage` is `null` and a `choices: []` chunk carries usage; the proxy already reads both shapes.

### Logs
- **Levels from the label after `[server] `** — Basalt prints `[server] {label:<8} {text}` (`tagged()`) and literal `[server] error: ...` / `[server] warning: ...` lines, on stdout or stderr. `error:` means error; `warning:` or the padded `warning` label means warning; every other `[server]` line is info, even if its text has `ERROR`. Before this change no level rule matched a line starting `[server] `, so all such lines were info; the new rule only raises the `error:` and `warning` labels.

### Stop Grace
- **Recipe value `stop_grace: 75`** — after SIGTERM Basalt sends its engine `QUIT` and waits up to 20 s, then terminate + 20 s, then kill + 20 s, then a 10 s exit timer: about 70 s at worst. A disk conversation cache (`--conversation-cache-disk-mib`, default off) makes the `QUIT` wait 300 s (about 350 s at worst); the docs say to raise `stop_grace` for that or accept losing the cache to SIGKILL. The engine runs in its own process group (`os.setpgid(0, 0)` in `serve/engine/lifeline.py`), so the switcher's group SIGTERM reaches only the server, which stops the engine with `QUIT`. On Linux the engine also has `PR_SET_PDEATHSIG = SIGKILL`, so a SIGKILL of the server takes the engine down too (read in the source, not tested).

### Verification Trade-off
- **Use a deterministic loopback fake pinned to `v0.9.0`** — a stdlib HTTP/1.0 fake installed as `basalt` on `PATH` and launched through the unmodified `config.example.yaml` recipe covers the 503 `starting` → 200 `"loaded": false` → `"loaded": true` sequence (no request before `true`), JSON and SSE (keep-alive comment, finish chunk with `timings` and usage or `null` usage, usage-only chunk, `[DONE]`), server-timed prompt and generation speed, an `Origin` refusal, the 501 for `/v1/embeddings`, log levels, and a 1 s engine close that finishes only because of `stop_grace` (and is killed without it). Basalt is not installed, no model is downloaded, and no GPU is used; real-hardware behavior (load time, stop time, how the engine stops) is not verified, and [CONFIGURATION](../CONFIGURATION.md#basalt) documents a manual check.

## P-20261220-02 — Multi-engine mode

User asked on 2026-12-20 to let several model servers run at the same time and chose the rules below in chat; the work was delivered as roadmap R-20261220-multi-engine (P-20261220-03 to P-20261220-08). User-facing rules: [Multi-engine mode](../CONTROL.md#multi-engine-mode).

### Scope
- **No VRAM management** — the switcher does not check whether engines fit in GPU memory and never stops one model to make room for another. The user starts and stops engines on `/control` or with the control API.
- **Automatic switching stays, for single mode only** — the user kept it because "there may still be legit usage". Single mode stays the default and unchanged, including automatic and quick switching.
- **Mode chosen at startup** — a `--multi-engine` flag, not a runtime setting: `PUT /api/v1/control/settings` always takes exactly three keys, and the config has no top-level settings. Combined with `--automatic-switch` or `--quick-switch` it is a usage error (exit 2); turning either switch on at runtime gets 400 `setting_not_supported`.

### Request Rules
- **A stopped model starts only when no engine is in use** — so the first request after a quiet period still loads its model. With any engine running, loading, stopping, or stuck after a failed stop, the request gets 409 `engine_not_running` instead of starting a second engine on its own.
- **Model-less requests** go to the only running engine; with several running they get 400 `model_required`.
- **One variant per model** — starting another variant of a model stops that model's running variant first; other engines are untouched.
- **Crashed engines are not counted** — an engine whose process exited does not count as "the only engine", does not block a start, and is left out of `engines`. It stays registered so a later start, stop, or shutdown still runs its hook. A first version counted it, which made `DELETE /api/v1/control/model` refuse with one live engine; review caught it and it was fixed before commit.

### Control API
- **New per-engine paths** `PUT`/`DELETE /api/v1/control/engines/{model}` (404 in single mode). The old endpoints keep working: `PUT /api/v1/control/model` starts without stopping others, and the body-less `DELETE /api/v1/control/model` stops the only engine or gets 409 `several_engines_running`.
- **Additive state** — `engines` in both modes (none or one entry in single mode), `multi_engine: true` in multi mode only. Single-mode scalar keys are unchanged. Engine entries carry no port, because the control state never exposes ports (the earlier privacy contract wins over the first plan, which listed one).
- **Reload per engine** — every running engine keeps its old settings until it stops; `running_changed` stays a bool and `running_changed_models` (multi mode only) names the engines.
- **`control_busy` per engine** — one engine's start or stop is never refused because another is busy. Config reload stays global: refused while any engine loads or stops.

### Logs and Stats
- **`[model]` prefix on upstream lines, multi mode only** — several engines share one log. The level is read from the original line, so backend level markers still work. Single-mode output is unchanged.
- **Stats** — `/stats/json` adds `running_models` (model ids) in multi mode only, and the global live rate sums the generating engines' counter rates when each has one. The dashboard marks every running engine.

### Accepted Differences
- **A client disconnect does not cancel a start** — requests join one shared load task per engine, so the engine keeps loading and later follows its idle timeout.
- **No limit on requests waiting for a start** — single mode allows 10 waiting requests (`MAX_QUEUE`) and answers more with 503.
- **Shutdown stops all engines in parallel**, each with its own hook and stop grace.

### Verification Trade-off
- **Fake model servers, real processes** — real-process E2E tests (`tests/test_multi_engine_e2e.py`) start fake HTTP servers through the real config loader, process start/stop, health checks, proxy, and control API; unit tests cover each rule. The panel and stats page were checked in a real browser against fake engines, and single-mode output was compared with the previous commit (same JSON keys, log lines, and rendered pages). No real model servers or GPUs were used.

## P-20261228-04 — Per-model idle timeout

User asked on 2026-12-28 for a way to keep a main engine loaded while an occasional one unloads by itself. User-facing rules: [Idle timeout per model](../CONFIGURATION.md#idle-timeout-per-model).

- **A config key, no panel or API setting** — `idle_timeout` sits on the entry (or inside a variant) like `stop_grace`. The control state and `/control` still show only the shared timeout.
- **The model's value wins in both directions** — 15m with a shared 0 unloads; 0 with a shared 30m never unloads. Changing the shared timeout skips engines with their own value, so their countdown is not restarted.
- **Carried on the process handle** — copied at spawn like `stop_grace`, so a reload does not change a running model. It is part of the reload spec in seconds, so rewriting `15m` as `900` does not count as a change.
- **One duration parser** — `src/duration.py` serves both `--idle-timeout` and the config, so both accept the same forms.
- **Real processes in tests** — `tests/test_idle_timeout_per_model_e2e.py` runs fake HTTP servers with 1 s timeouts in both modes; parsing, reload, and the settings change have unit tests.

## P-20261231-01 — Sushi Compatibility

User asked for Sushi support on 2026-12-31 and waived sign-off on the plan. User-facing recipe and limits: [Sushi](../CONFIGURATION.md#sushi).

### Backend Integration
- **Reuse the generic foreground-command contract** — Sushi (beamivalice/sushi) at release `v2.0.0` (tag commit `c9c2d70`) runs `sushi serve --model DIR` in the foreground, binds `127.0.0.1`, takes `--port`, and answers `/health` with 503 until the model is loaded. No adapter, dependency, health change, or proxy change is added. It runs only on Apple silicon, so it was not run here.
- **`--alias <config key>` is required** — Sushi answers 404 for a name it does not know, and an alias replaces the pack's own name.
- **`--log-file off`** — Sushi names its log file after the port, and the switcher assigns a new port at each start.

### Prompt, Generation, and Live Speed
- **`timings.cached_n` marks a whole-prompt `prompt_n`** — a valid `cached_n` in the same event switches the count of new tokens to `prompt_n − cached_n` ([why](../STATISTICS.md#accurate-prompt-and-generation-speed)); no backend name is checked, and `timings` without that key are read as before. `cached_n` also fills the slot of `cache_n`.
- **`sushi:generation_tokens_live` before `vllm:generation_tokens_total`** — Sushi exposes both, but the vLLM-named counter grows only when a request succeeds, so the live rate would read 0 and then spike. The Sushi one is typed gauge but is a running total that grows once per decode tick and never falls. vLLM has no metric of that name, so its behavior is unchanged.
- **Unknown** — whether `predicted_ms` leaves out the first token.

### Logs
- **A fixed list of texts instead of a prefix rule** — Sushi prints no level tag and no common prefix. The rules copy texts from `log.err` and `log.warn` calls a proxy user would meet, and were checked against the literal `log.info` texts in the saved sources. They run only on lines that no other rule matches. Unlisted lines stay info: a missed warning is better than a normal line shown as an error. A new Sushi release may change the texts.

### Stop Grace
- **Recipe value `stop_grace: 60`** — Sushi waits up to 35 s for connections after SIGTERM, then tears down its scheduler (joins the inference thread, unloads the model) with no time limit. The other 25 s are a judgement, not a measurement.

### Verification Trade-off
- **Use a deterministic loopback fake pinned to `v2.0.0`** — a stdlib fake installed as `sushi` on `PATH` and launched through the unmodified `config.example.yaml` recipe covers readiness, JSON and SSE, partly and fully cached prompts, the live counter, log levels, a failed load, SIGTERM during a load, and a stop slower than the default wait (killed without `stop_grace`). Load time, stop time, and real speeds are not verified; [CONFIGURATION](../CONFIGURATION.md#sushi) documents a manual check.
