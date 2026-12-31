# Configuration and backend recipes

How to write the YAML config that maps model names to launch commands, and recipes for each supported backend server: [SGLang](#sglang), [NInfer](#ninfer), [TabbyAPI](#tabbyapi), [Strata](#strata), [TensorFold](#tensorfold), [Splash](#splash), [Basalt](#basalt), and [Sushi](#sushi). When a request may load or replace a model is covered in [switching and the control panel](CONTROL.md).

## Configuration

YAML file mapping model names to commands:

```yaml
llama-3.1-8b: "llama-server --model /path/to/model.gguf --port ${PORT} --ctx-size 8192"
mistral-7b: "llama-server --model /path/to/mistral-7b.gguf --port ${PORT}"
```

- `${PORT}` — replaced at runtime with a free port. A direct command that uses `${PORT}` gets only that replacement: no `--port` flag is added or changed.
- Commands run in the foreground; the switcher manages their lifecycle.
- A command whose first word is a path to a **text file** is a script: the switcher runs a temp copy with the port rewritten. A path to a program (`/opt/llama/llama-server --model m.gguf`) is a direct command, the same as one found on `PATH`: its `--port` flag is replaced, or `--port <N>` is added. Text means UTF-8 without NUL bytes; anything else counts as a program.
- Model and variant names must be strings. Quote a name that YAML reads as a number, a boolean, null, or a date, such as `"70"`, `"yes"`, `"null"`, or `"2024-01-01"`; otherwise the switcher refuses the config (at startup and on reload) and names the value, for example `Model name 70 (int) must be a string`.
- One name can have several launch commands (for example text and vision): see [Model variants](#model-variants).
- A slow server can get more time to stop cleanly before SIGKILL: see [Stop grace period](#stop-grace-period).
- After editing the file, apply it without a restart: see [Reloading the config](CONTROL.md#reloading-the-config).

### Optional shutdown hooks

String entries and mappings with `cmd` remain supported. A mapping can also
specify a user-owned local shutdown command:

```yaml
my-model:
  cmd: "my-model-server --port ${PORT}"
  shutdown_cmd: "/path/to/stop-my-model --model my-model"
  shutdown_timeout: 30
```

`shutdown_cmd` must be a nonempty, parseable command. `shutdown_timeout` defaults
to 30 seconds and must be a positive finite number (not a boolean); specifying
it without a hook is rejected. Hooks run locally by direct execution, with no
implicit shell, inherited environment and working directory, and disconnected
stdin. Arguments are literal: no `${PORT}`, environment expansion, or startup
port rewriting applies. Hook stdout/stderr are discarded; hook commands and
script output are not included in API errors or hook logs.

The hook runs **before** local process-group termination on switches (including
supersession), manual/idle unload, post-spawn startup failures or cancellation,
and graceful shutdown—even if the launcher has already exited. A failed exec
before a process handle exists does not run a hook. Local termination is always
attempted, even when the hook fails. A replacement starts only after the hook
exits zero and local cleanup is confirmed. Missing executables, nonzero exit,
timeout, or unresolved process groups fail closed as `process_cleanup_failed`.
Later lifecycle attempts retry only unfinished stages; there is no automatic
retry loop. Successful stages and stop statistics are not repeated.

Scripts must be model-scoped, idempotent, noninteractive, and wait until their
workers have actually stopped; already stopped must count as success. Exit zero
is the script's confirmation, **not independent verification of remote state**.
No remote scripts or SSH integration are included. See
[service stop budgets and limitations](SETUP.md#shutdown-hook-stop-budgets).

### Stop grace period

When a model stops (swap, unload, idle unload, or switcher shutdown), the
switcher sends SIGTERM to its process group, waits, then sends SIGKILL to
whatever is left. The wait is 3 seconds unless the entry sets `stop_grace`
(seconds):

```yaml
my-model:
  cmd: "my-model-server --port ${PORT}"
  stop_grace: 20
```

`stop_grace` must be a positive finite number (not a boolean) and does not
need `shutdown_cmd`. Set it on a mapping entry or inside a variant, not next
to `variants`. The wait ends as soon as the process group is gone, so a large
value costs time only when the server is slow to exit. It runs after the
optional shutdown hook, so include it in any service stop timeout. A running
model keeps the value it started with; a [reload](CONTROL.md#reloading-the-config)
applies a new value at its next start. The recipes for [Strata](#strata)
(`stop_grace: 25`), [TensorFold](#tensorfold) on MLX (`stop_grace: 130`),
[Splash](#splash) (`stop_grace: 20`), [Basalt](#basalt) (`stop_grace: 75`),
and [Sushi](#sushi) (`stop_grace: 60`) set it; each section explains its value.

### Idle timeout per model

Set `idle_timeout` on an entry to give that model its own idle timeout. It
wins over the shared one (`--idle-timeout`, or the value set on `/control`) in
both directions; entries without it use the shared one. For example, start with
`--multi-engine --idle-timeout 0` to keep the main model loaded while an
occasional one unloads after 15 minutes without traffic:

```yaml
main-model: "my-model-server --model main --port ${PORT}"
occasional-model:
  cmd: "my-model-server --model occasional --port ${PORT}"
  idle_timeout: 15m
```

The values are those of `--idle-timeout`: whole seconds, or a whole number with
`s`, `m`, or `h` (`900`, `900s`, `15m`, `1h`). `0` means never unload when idle,
even if the shared timeout is on. Other text, fractions, and negative numbers
are config errors. Write a plain number or a value with a unit: YAML itself
turns unquoted forms such as `030`, `1:30`, and `1_800` into other integers
(24, 90, and 1800). For a [variant model](#model-variants), set it inside each
variant, not next to `variants`.

- In multi-engine mode, a request does not restart an unloaded engine while
  another engine runs: it gets 409 `engine_not_running`, and you start the
  engine yourself ([request rules](CONTROL.md#requests-in-multi-engine-mode)).
- `/control` shows only the shared timeout, not a model's own value. Changing it
  there does not affect a running model that has its own value, not even
  its current countdown.
- A running model keeps the value it started with; a
  [reload](CONTROL.md#reloading-the-config) applies a new value at its next
  start.

### Model variants

A variant entry gives one model name several launch commands. Clients (for
example an agent harness) always send the same name; you pick which variant
runs from the [control panel or API](CONTROL.md#control-panel-and-runtime-api). The
client never sees the switch.

```yaml
qwen3.8-27b:
  default: text            # optional; the first variant if omitted
  variants:
    text: "llama-server --model /path/to/qwen3.8-27b.gguf --port ${PORT} -a qwen3.8-27b"
    vision:
      cmd: "other-server --model /path/to/qwen3.8-27b-vl --port ${PORT} --served-model-name qwen3.8-27b"
      shutdown_cmd: "/path/to/stop-other-server"
      shutdown_timeout: 30
```

- Each variant is a command string or a mapping with `cmd` and optional
  `shutdown_cmd` / `shutdown_timeout` / `stop_grace` / `idle_timeout`, with the same rules as a plain entry.
  Each variant gets its own port and its own [shutdown hook](#optional-shutdown-hooks).
- Only `variants` and `default` may sit beside each other at the top of the
  entry; `cmd`, `shutdown_cmd`, `shutdown_timeout`, or any other key there is a
  config error. Unknown keys inside a variant are errors too. `default` must name
  a variant, and `default` without `variants` is an error. Model and variant
  names must not contain `@`.
- Inside the switcher each variant is a separate model with the id
  `name@variant` (`qwen3.8-27b@vision`). That id appears in `active_model`,
  `pending_model`, logs, and [statistics](STATISTICS.md#statistics) rows (one row per variant).
  Clients cannot use it: a request for `qwen3.8-27b@vision` gets 404.
- A request for `qwen3.8-27b` goes to the active variant, which starts as
  `default` (or the [remembered variant](#remembered-variant)). Switching the variant stops the running one (its own hook first),
  starts the new one, and sends later `qwen3.8-27b` requests to it.
- The request body is forwarded unchanged, so every variant's server must
  accept the public name (`-a`, `--served-model-name`, or the like).
- `GET /v1/models` lists `qwen3.8-27b` once, not the variants.
- A [config reload](CONTROL.md#reloading-the-config) keeps the chosen variant
  (unless that variant was removed), even if you changed `default`. A
  restart starts on the [remembered variant](#remembered-variant) unless the
  YAML changed.

#### Remembered variant

The switcher remembers the active variant of each variant model across
restarts. It keeps them in a JSON state file next to the config, named after
the config file: `config.yaml` → `config.state.json`. The YAML file is never
written.

```json
{
  "version": 1,
  "variants": {"qwen3.8-27b": {"active": "vision", "default": "text"}}
}
```

- **Written** when you pick a variant on `/control` or with
  `PUT /api/v1/control/model` (`{"model": ..., "variant": ...}`) or, in
  [multi-engine mode](CONTROL.md#engine-endpoints),
  `PUT /api/v1/control/engines/{model}` (`{"variant": ...}`), and after a
  config reload that changes what it holds (for example the active variant
  was removed, so the entry fell back to `default:`). It is written only when
  something changed, through a temp file in the same folder, so a crash never
  leaves half a file. `default` is the YAML `default:` at the time of the pick.
- **Read** once at start. The saved variant is used only if that variant
  still exists and the entry's `default:` is the same as when it was saved.
  Otherwise the YAML `default:` wins. In other words, editing `default:` in the
  YAML overrides an older pick. The log says what happened:

  ```text
  Variant state: qwen3.8-27b restored to variant 'vision'
  Variant state: qwen3.8-27b starts on default 'text'; saved variant 'vision' ignored because default changed from 'big'
  Variant state: qwen3.8-27b starts on variant 'vision' (saved, and now also the default)
  Variant state: qwen3.8-27b starts on default 'text'; saved variant 'vision' no longer exists
  ```

  The last line is a warning; the others are info lines. A saved entry whose
  pick was, and still is, the YAML default logs nothing, the same as a missing
  entry.

- **Problems never stop the switcher.** A missing file is normal (all
  defaults, no message). An unreadable or invalid file logs a warning and
  uses the YAML defaults. A failed write logs
  `Could not save variant state to config.state.json: ...`; the switch still
  happens, and the next restart uses the last saved pick or the default.
- A variant kept by a reload keeps the `default:` it started or was picked
  under, so a `default:` edit wins at the next restart whether or not you
  reloaded first. This holds for a picked variant and for an old default
  that stayed active only because of the reload.
- To forget all picks, stop the switcher and delete the state file. It is
  machine-local, like `config.yaml`; `.gitignore` excludes `*.state.json`.

## SGLang

[SGLang](https://docs.sglang.io/) works through the generic foreground-process interface. Follow its official [quickstart and installation guidance](https://docs.sglang.io/docs/get-started/quickstart) for your platform and accelerator, and confirm that the selected model fits the available device memory. The supported integration described here targets the OpenAI-compatible API behavior in [SGLang v0.5.19](https://github.com/sgl-project/sglang/releases/tag/v0.5.19).

Use `sglang serve`, bind it to loopback, and make the config key, `--served-model-name`, and API request `model` identical:

```yaml
qwen2.5-7b-sglang: "sglang serve --model-path /path/to/Qwen2.5-7B-Instruct --served-model-name qwen2.5-7b-sglang --host 127.0.0.1 --port ${PORT}"
```

Model-switcher executes commands directly rather than through a shell. The `sglang` executable must therefore be available in the environment that runs model-switcher; shell activation, pipes, and inline environment assignments are not interpreted.

During normal SGLang startup, `/health` returns 503 while model warm-up continues and 200 only when the server is ready, even though `/v1/models` may already return 200. Model-switcher treats an implemented `/health` endpoint as authoritative and uses `/v1/models` as a readiness fallback only when `/health` returns 404 or 405.

OpenAI-compatible Chat Completions JSON and SSE streams are forwarded unchanged, including the terminal `data: [DONE]`. SGLang accepts the switcher's automatic `stream_options: {"include_usage": true}` addition for streamed Chat Completions. If the selected SGLang version and model expose `POST /v1/responses`, its named SSE events are also passed through unchanged; that endpoint is optional in SGLang and is not guaranteed by a successful health check. SGLang-native endpoints such as `/generate` are not covered by this integration.

For a hardware-backed smoke check, start model-switcher with this config. Models start lazily, so in another terminal first send a model-selecting request; it will wait while SGLang starts:

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen2.5-7b-sglang","messages":[{"role":"user","content":"Hello"}]}'
```

Once the startup log shows SGLang's assigned port, inspect readiness and the advertised model ID. After `/health` returns 200 and the trigger request completes, repeat the non-streaming request above and then check streaming:

```bash
curl -i http://127.0.0.1:<assigned-port>/health
curl http://127.0.0.1:<assigned-port>/v1/models
curl -N http://127.0.0.1:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen2.5-7b-sglang","messages":[{"role":"user","content":"Hello"}],"stream":true}'
```

On a swap or shutdown, model-switcher sends SIGTERM to SGLang's process group, waits for the existing grace period, and uses its forced-stop fallback if needed.

## NInfer

[NInfer](https://github.com/Neroued/ninfer) works through the same foreground-process interface. At the time this support was added, NInfer required 64-bit Linux, an RTX 5090 (SM120a), CUDA Toolkit 13.1 or newer, and a supported `.ninfer` artifact; check its upstream documentation for current requirements and build instructions.

Use the artifact's exact embedded model ID as the config key. Do not pass a `--model-id` override:

```yaml
qwen3.8-27b: "/path/to/ninfer/build/apps/ninfer-serve /path/to/models/qwen3_8_27b_nvfp4.ninfer --host 127.0.0.1 --port ${PORT}"
```

Current NInfer artifacts expose these embedded IDs:

- `qwen3.6-27b`
- `qwen3.8-27b`
- `qwen3.6-35b-a3b`

The API request's `model` must match the config key exactly, including case. The groupwise and NVFP4 artifacts for each 27B family share the same embedded ID, so two separate entries for both weight variants of that family would need the same config key, which is impossible. Configure them as [variants](#model-variants) of that one ID instead and pick the active artifact from `/control`; the request `model` stays the embedded ID. Model-switcher does not rewrite model IDs.

NInfer's `/health` becomes available after model loading and warm-up. Model-switcher then proxies its OpenAI-compatible JSON and SSE output unchanged: Chat Completions streams end with `data: [DONE]`, while Responses API streams use named `event:` records and a terminal response event without `[DONE]`. Upstream statuses, error bodies, and headers such as `x-request-id` are forwarded normally. On a swap or shutdown, model-switcher sends SIGTERM before its existing forced-stop fallback.

## TabbyAPI

[TabbyAPI](https://github.com/theroyallab/tabbyAPI) (ExLlamaV3) works through the same foreground-process interface. This integration targets TabbyAPI master at commit `816c321`. Install TabbyAPI in its own folder by following its upstream guide (the default install creates `venv/` in that folder) and pick an ExLlamaV3 model that fits your GPU memory; TabbyAPI is not a model-switcher dependency.

Start `main.py` from the TabbyAPI folder, bind it to loopback, and make the config key equal to the model folder name passed to `--model-name`:

```yaml
qwen3-8b-exl3: 'bash -c "cd /path/to/tabbyAPI && TABBY_LOG_CONSOLE_WIDTH=1000 exec venv/bin/python main.py --host 127.0.0.1 --port ${PORT} --model-dir /path/to/models --model-name qwen3-8b-exl3 --disable-auth true"'
```

Why the recipe looks like this:

- **`bash -c` and `cd`** — model-switcher executes commands directly rather than through a shell, and TabbyAPI reads `config.yml`, `api_tokens.yml`, and writes `logs/` relative to the current folder. The `bash -c "cd ... && exec ..."` wrapper sets that folder; `exec` makes TabbyAPI replace the shell, so the pid and exit code the switcher tracks and logs are TabbyAPI's, not bash's. The stop signal goes to the whole process group either way.
- **`main.py`, not `start.sh`** — `start.sh` / `start.py` may create a venv, run `pip install`, or ask questions on first run. The switcher needs a non-interactive foreground server, so run `main.py` with the already installed venv.
- **No `--config`** — with `--config <file>` TabbyAPI drops the other command-line flags, so the assigned `--port` would be lost. Without it, TabbyAPI still reads `config.yml` in its folder, and command-line flags override values from `config.yml`.
- **Bool flags need a value** — TabbyAPI builds its flags from the config schema, so write `--disable-auth true`, not a bare `--disable-auth`.
- **`TABBY_LOG_CONSOLE_WIDTH`** — when output is piped, TabbyAPI wraps log lines at 80 columns. A wide console keeps each message on one line so model-switcher can read its level; multi-line messages (for example tracebacks) still add indented continuation lines, which are logged as info. Lines like `12:34:56.789 WARNING: ...` are logged as warnings, `ERROR:` and `CRITICAL:` as errors, and `INFO:`, `SUCCESS:`, `DEBUG:`, `TRACE:` as info. `--log-timestamps false` (no time prefix) also works.

**Model name.** TabbyAPI loads the one model given by `--model-name` and names it after that folder. With inline model loading off (the default), it ignores the request `model`; callers with admin rights get a TabbyAPI warning on every request whose `model` differs from the folder name. Keep the config key, the folder name, and the request `model` identical, and keep `inline_model_loading` off so a request cannot load a different model behind the switcher's back.

**Authentication.** TabbyAPI has no command-line flag or environment variable for a pre-set API key; keys live only in `api_tokens.yml`. The example therefore uses `--disable-auth true`. With auth disabled, every caller is a TabbyAPI admin: anyone who can reach the switcher can use TabbyAPI admin routes (for example load or unload models, or list the whole model folder) if those paths reach it. Only expose the switcher to trusted clients in that case. To keep auth on, drop `--disable-auth true` and write your own keys into `api_tokens.yml` in the TabbyAPI folder:

```yaml
api_key: your-api-key
admin_key: your-admin-key
```

Clients then send `x-api-key: <key>` or `Authorization: Bearer <key>`; model-switcher forwards both headers unchanged. Readiness still works because TabbyAPI's `/health` needs no key.

**Readiness and output.** TabbyAPI opens its port only after the startup model has loaded, then `GET /health` returns 200 with `{"status":"healthy"}`. Chat and text completion streams use `\r\n` line endings, `: ping` keep-alive comments, and end with `data: [DONE]`; model-switcher passes them through unchanged. TabbyAPI honours the switcher's automatic `stream_options: {"include_usage": true}` and sends usage (including `prompt_tokens_details.cached_tokens`) in a final chunk, so token statistics are recorded. If a client asks for `return_progress`, the prefill progress chunks do not count as the first token; time to first token starts at the first generated text.

**Ports.** If the assigned port is busy, TabbyAPI binds port + 1 instead and logs `WARNING: Port X is currently in use. Switching to X+1`, which model-switcher shows as a warning. Model-switcher probes only the assigned port, and another program can claim it before TabbyAPI starts. The switcher keeps checking and routing to that assigned port; it does not follow TabbyAPI to port + 1. Readiness then times out on the assigned port, unless that program answers `GET /health` with 200; in that case model-switcher treats it as ready and sends requests to the wrong server.

**Stopping.** On a swap or shutdown, model-switcher sends SIGTERM to the process group, waits for the existing grace period, and uses its forced-stop fallback if needed. Tensor-parallel workers run in the same process group. After a forced stop (SIGKILL), tensor-parallel runs may leave shared-memory segments in `/dev/shm`; check for and remove stale ones if memory runs short.

For a manual smoke check on real hardware, start model-switcher with the recipe above, then:

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen3-8b-exl3","messages":[{"role":"user","content":"Hello"}]}'
curl -N http://127.0.0.1:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen3-8b-exl3","messages":[{"role":"user","content":"Hello"}],"stream":true}'
curl -N http://127.0.0.1:8080/v1/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen3-8b-exl3","prompt":"Hello","stream":true}'
```

The first request waits while TabbyAPI loads the model. Confirm both streams end with `data: [DONE]` and that `/stats` shows prompt and completion tokens for the model. Automated tests use local fake servers and do not run TabbyAPI, download models, or need a GPU.

## Strata

[Strata](https://github.com/Niko1221/Strata) (a Qwen3.8-Flash-Next inference engine with a small Python HTTP front end) works through the same foreground-process interface. This integration targets Strata at commit `6f32ec0` (2026-10-04); Strata changes quickly, so newer commits may differ. Install it in its own folder with its setup script, which builds the engine and writes a `strata-<model>.json` config next to a `run-<model>.sh` script; Strata is not a model-switcher dependency.

Run `serve/server.py` from the Strata repo root and pass `--engine strata`:

```yaml
qwen3.8-flash-next:
  cmd: "env -C /path/to/Strata python serve/server.py --engine strata --config strata-qwen3.8-flash-next.json --port ${PORT}"
  stop_grace: 25
```

Why the recipe looks like this:

- **`--engine strata`** — the default engine is `mock`, which returns fake replies without loading a model.
- **`env -C`** — model-switcher executes commands directly rather than through a shell, and Strata expects to start from its repo root (its own `run-<model>.sh` does the same; the `--config` path is relative to it). `env -C <dir>` sets that folder without a shell; it needs GNU coreutils 8.28 or newer (macOS and BusyBox `env` lack `-C`).
- **`python`** — must be the Python that Strata was installed with. Debian and Ubuntu may have no `python` command, so write `python3` or the full path to Strata's venv Python (for example `/path/to/Strata/<venv>/bin/python`).
- **`--port ${PORT}`** — the switcher assigns the port. Strata already binds `127.0.0.1` by default; the model path lives in the JSON config, not on the command line.
- **`stop_grace: 25`** — gives Strata time to stop its engine cleanly; see **Stopping** below.

**Model name.** Strata serves one model and accepts any `model` name in a request, so the switcher's routing decides which model runs. Use the same name for the config key and the request `model`; it does not have to match Strata's own `model_name`.

**Readiness.** Strata opens its port only after the model has loaded, which can take minutes. Raise the switcher's `--timeout` (default 60 s) above your load time, for example `--timeout 600`. Then `GET /health` returns 200 with `"loaded": true`. A 200 with `"loaded": false` (Strata's lazy mode or after its own idle unload) counts as still loading. Leave Strata's own lazy loading and idle unload off: do not pass `--lazy` or `--idle-unload`, and check that the JSON config does not set `lazy_load` or `idle_unload_s`. The switcher already loads on demand and unloads idle models.

**Output.** Chat completions JSON and SSE pass through unchanged, including `: keep-alive` comments, `reasoning_content` deltas, and the final `data: [DONE]`. Strata ignores the switcher's automatic `stream_options` and always sends usage (with `prompt_tokens_details.cached_tokens`) plus llama.cpp-style `timings` on the final chunk, so token counts and server-timed prompt and generation speed are recorded. Strata has no `/v1/completions` or embeddings; such requests get Strata's 404. `/v1/messages` and `/v1/responses` are passed through but not covered by the tests here. Strata runs one request at a time by default and queues the rest.

**Request guards.** Without an API key, Strata refuses (403) any request whose `Host` is a DNS name other than `localhost`, to guard against DNS rebinding. The switcher already replaces `Host` with `127.0.0.1:<port>` ([How It Works](ARCHITECTURE.md#how-it-works)), so clients can use any name, for example `http://dgx1:8080`, and you do not need `STRATA_ALLOWED_HOSTS`.

Strata's source (commit `6f32ec0`, not tested here) has two more guards for `/v1/*` POST requests without an API key: a browser `Origin` header from another site gets 403, and a non-JSON `Content-Type` gets 415. The switcher passes `Origin` through unchanged, so a web page on another site that calls the switcher directly needs an API key (`--api-key` or `STRATA_API_KEY`, sent by the client). Whether Strata has a setting that allows other origins without a key was not checked.

**Logs.** Strata prints plain lines that start with `[strata] `. Lines with the word `WARNING` or `WARN` are logged as warnings, lines with `ERROR`, `FATAL`, or `CRITICAL` as errors, and the rest as info. Only upper-case words count, so a line such as `[strata] the engine reported an error: ...` stays info.

**Stopping.** On a swap or shutdown, model-switcher sends SIGTERM to the process group (the Python server and the engine). Strata's server then stops HTTP, tells the engine to quit, and waits up to 20 s for it to free tens of GB of memory before forcing it. With the default 3 s wait, the switcher would send SIGKILL partway through; `stop_grace: 25` covers that clean step ([stop grace period](#stop-grace-period)). The wait ends as soon as Strata exits, so a quick stop costs no extra time. Whether the engine itself exits at once on the group's SIGTERM is not known (its signal handling was not read). After a SIGKILL the operating system should still free the memory when the processes exit (expected, not tested).

For a manual smoke check on real hardware, start model-switcher with the recipe above and a long `--timeout`, then:

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen3.8-flash-next","messages":[{"role":"user","content":"Hello"}]}'
curl -N http://127.0.0.1:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen3.8-flash-next","messages":[{"role":"user","content":"Hello"}],"stream":true}'
```

The first request waits while Strata loads the model. Confirm the reply is real text (not a mock reply), the stream ends with `data: [DONE]`, `/stats` shows prompt and generation speed for the model, and the same requests work through the switcher's network name (for example `http://dgx1:8080`). After a swap, check with `nvidia-smi` that GPU memory was freed. Automated tests use local fake servers and do not run Strata, download models, or need a GPU; this support has not yet been tried on real hardware.

## TensorFold

[TensorFold](https://github.com/ashhart/TensorFold) (an OpenAI-compatible server for Apple Silicon through MLX, and for NVIDIA GPUs through CUDA) works through the same foreground-process interface. This integration targets TensorFold at commit `609ca419` (release 0.6.5, 2026-10-03); newer releases may differ. Install it with its own instructions (for example `pip install` into its own venv, or Homebrew on macOS); TensorFold is not a model-switcher dependency.

```yaml
qwen3.8-27b-tensorfold:
  cmd: 'bash -c "PYTHONUNBUFFERED=1 exec tensorfold serve TensorFold/Qwen3.8-27B-MLX-4bit --host 127.0.0.1 --port ${PORT} --name qwen3.8-27b-tensorfold --no-update-check"'
  stop_grace: 130
```

Why the recipe looks like this:

- **`PYTHONUNBUFFERED=1`** — TensorFold prints its request lines without flushing. On the switcher's pipe they would sit in a buffer and show up late or only at exit. The switcher runs commands without a shell, so a `VAR=value` prefix needs a wrapper: here `bash -c`. `env PYTHONUNBUFFERED=1 tensorfold serve ...` works too.
- **`exec`** — bash replaces itself with TensorFold, so there is one process, and the pid and exit code the switcher tracks and logs are TensorFold's, not bash's. The stop signal goes to the whole process group either way.
- **`tensorfold serve MODEL`** — `MODEL` is a Hugging Face repo id or a local folder. Write the full path to `tensorfold` (for example `/path/to/venv/bin/tensorfold`) if it is not on the switcher's `PATH`.
- **`--host 127.0.0.1 --port ${PORT}`** — the switcher assigns the port; TensorFold's default port is 8080, which would clash with the switcher.
- **`--name ID`** — the model name TensorFold reports in `/v1/models` and replies. Use the config key.
- **`--no-update-check`** — skips TensorFold's network release check at startup.
- **`stop_grace: 130`** — gives TensorFold on MLX time to save its checkpoints; see **Stopping** below.

**Model name.** TensorFold serves one model, and the request `model` is not enforced: any name works. The switcher's routing decides which model runs.

**Readiness.** TensorFold opens its port only after the model has loaded, and `GET /health` then returns 200 with `"status": "ok"`, so the existing readiness check works unchanged. The first launch also downloads the model, which can take a long time. Download it ahead with `tensorfold pull MODEL`, or raise the switcher's `--timeout` (default 60 s) above the download and load time, for example `--timeout 600`.

**Output and stats.** Chat completions JSON and SSE pass through unchanged. TensorFold supports the switcher's automatic `stream_options.include_usage`: the stream's finish chunk carries a top-level `tensorfold` object, then usage (with `prompt_tokens_details.cached_tokens`) comes in its own chunk before `data: [DONE]`. Non-streaming replies carry both on the body. TensorFold sends no llama.cpp-style `timings`, so:

- **Prompt speed** comes from the server: `prompt − cached` ÷ `tensorfold.prefill_seconds` (MLX) or `tensorfold.prefill_s` (CUDA), both in seconds. On MLX this time starts when the request is submitted, so it also includes waiting in TensorFold's own queue when several requests run at once.
- **Generation speed** comes from the switcher's own stream timing. TensorFold's `tokens_per_second` is not used, and non-streaming generation is not timed.

`/v1/completions`, `/v1/messages`, and `/v1/responses` are passed through but not covered by the tests here.

**Logs.** TensorFold prints plain lines that start with `[tensorfold] `. A message that starts with `warning:` is logged as a warning, one that starts with `error:`, `request error:`, or `stream error:` as an error (any letter case), and the rest as info. The words must come first: `[tensorfold] snapshot save failed: ...` stays info. Python tracebacks after a `request error:` line go to stderr without the prefix and are logged as info.

**Stopping.** On a swap or shutdown, model-switcher sends SIGTERM to the process group. TensorFold stops cleanly on SIGTERM, but on MLX it first saves recent conversation checkpoints to disk, which may take longer than the default 3 s wait (TensorFold allows up to 120 s; real times not measured). `stop_grace: 130` lets it finish ([stop grace period](#stop-grace-period)); the wait ends as soon as TensorFold exits, so a quick stop costs no extra time. A slow save delays the next model's start by that long, so you may prefer a lower value or none: a SIGKILL loses only those checkpoints, which are a cache, and replies already sent are not affected. The value is for MLX; how long a CUDA stop takes was not checked. Under systemd, 130 s is longer than the default 90 s stop timeout, so raise `TimeoutStopSec` to cover it (see [SETUP](SETUP.md)).

**Multi-GPU.** Only single-process serving fits the switcher. TensorFold's `--tp 2` runs one process per machine (rank 0 serves HTTP, rank 1 follows); the switcher can start only rank 0 on its own machine, so `--tp 2` is not supported.

For a manual check on real hardware, start model-switcher with the recipe above and a long `--timeout`, then:

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen3.8-27b-tensorfold","messages":[{"role":"user","content":"Hello"}]}'
curl -N http://127.0.0.1:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen3.8-27b-tensorfold","messages":[{"role":"user","content":"Hello"}],"stream":true}'
```

The first request waits while TensorFold loads (and maybe downloads) the model. Confirm the stream ends with `data: [DONE]`, `/stats` shows prompt and generation speed for the model, and `[tensorfold] ` request lines appear in the switcher log while the server runs. Automated tests use a local fake server and do not run TensorFold, download models, or need a GPU; this support has not yet been tried on real hardware.

## Splash

[Splash](https://github.com/incoai/splash) (an OpenAI- and Anthropic-compatible inference server for Apple silicon) works through the same foreground-process interface. It runs only on Apple M3 or newer with macOS 26.4 or later, so the switcher must run on that Mac. This integration targets Splash at commit `39a9738` (release 1.4.1); newer releases may differ. Install it with its own instructions (for example `brew install incoai/tap/splash`); Splash is not a model-switcher dependency.

```yaml
qwen3.8-27b-splash:
  cmd: "splash serve --model local/qwen3.8-27b --model-dir /path/to/Qwen3.8-27B-UD-Q4_K_M.gguf --served-model-name qwen3.8-27b-splash --port ${PORT}"
  stop_grace: 20
```

Why the recipe looks like this:

- **`splash serve --model OWNER/REPO`** — with `--model-dir`, `--model` is only the name Splash reports. Without `--model-dir`, it is the Hugging Face model (`OWNER/REPO[:VARIANT]`) that Splash downloads on first start. Write the full path to `splash` (for example `/opt/homebrew/bin/splash`) if it is not on the switcher's `PATH`.
- **`--model-dir PATH`** — serves a local GGUF file or GGUF/MLX folder without contacting the Hub, so a start does not wait for a download. Splash still takes the family's draft model from the Hub cache unless you pass `--draft-model`.
- **`--served-model-name KEY`** — Splash refuses (404 `model_not_found`) a request whose `model` is neither its `--model` name nor an alias. The switcher forwards the request body unchanged, so add the config key as an alias. Replies still report the `--model` name (Splash's `--announce-served-name` changes that).
- **`--port ${PORT}`** — the switcher assigns the port; Splash's default is 8000 (or `SPLASH_PORT`). Splash binds `127.0.0.1` by default.
- **`stop_grace: 20`** — gives Splash time to close its engine; see **Stopping** below.

**Readiness.** Splash binds its port early but accepts connections only after the engine has loaded, then prints `Ready · ...`. `GET /health` then returns 200 `{"status": "ok"}`, so the existing readiness check works unchanged. Loading a large model can take minutes, and a first start without `--model-dir` also downloads it. Raise the switcher's `--timeout` (default 60 s) above that time, for example `--timeout 600`.

**Idle memory.** Splash has its own idle release: after `--idle-release` (default `10m`) without a request, it frees the model weights but keeps running, and the next request loads them back first, so that request waits longer. `/health` stays 200 the whole time, so the switcher still sees the model as loaded. The switcher's own idle unload (`--idle-timeout`, default 30m) stops the whole process instead. Keep Splash's release if you want memory back sooner, or add `--idle-release off` to the recipe and let `--idle-timeout` alone decide. Neither choice was tried on real hardware.

**Output and stats.** Chat completions JSON and SSE pass through unchanged, including `: splash-keepalive` comments, `prompt_progress` chunks, and the final `data: [DONE]`. Splash supports the switcher's automatic `stream_options.include_usage`: the finish chunk carries llama.cpp-style `timings`, then usage (with `prompt_tokens_details.cached_tokens`) and a `metrics` object come in their own chunk. Non-streaming replies carry all three on the body. Splash's `timings` counts differ from llama.cpp's, so:

- **Prompt speed** is `metrics.prefill.tokens` ÷ `timings.prompt_ms`. Splash's `timings.prompt_n` counts cached prompt tokens too, so on a cache hit it would make prompt speed look many times higher.
- **Generation speed** is `metrics.decode.tokens` ÷ `timings.predicted_ms`. `predicted_ms` starts after Splash's first output, which can hold several tokens at once (speculative decoding); `metrics.decode.tokens` leaves those tokens out, and `timings.predicted_n` does not.

Without `metrics` (for example a stream on a path where the switcher does not add `include_usage`), the `timings` counts are used as they are. `/v1/completions`, `/v1/messages`, and `/v1/responses` are passed through but not covered by the tests here.

**Request guards.** Splash refuses (403) a request whose `Host` is not its bind address, `localhost`, `127.0.0.1`, or `::1`. The switcher sends `127.0.0.1:<port>` as `Host` ([How It Works](ARCHITECTURE.md#how-it-works)), so clients on the LAN can use the switcher's network name (for example `http://mac:8080`). A browser `Origin` header from a site Splash does not allow also gets 403. The switcher passes `Origin` through unchanged, so a web page on another site needs Splash's `--allowed-origin`.

**Logs.** Splash prints `HH:MM:SS <event> · <details>` lines. The events `Error ·`, `Engine failed ·`, `Engine restart failed ·`, and `Engine stopped ·` are logged as errors, `Warning ·` and `Refused ·` as warnings, and the rest (`Loading`, `Ready`, `Started`, `Done`, ...) as info. The event must come right after the time, with that exact case. The native engine's `error: ...` lines, printed before it exits, are logged as errors too.

**Stopping.** On a swap or shutdown, model-switcher sends SIGTERM to the process group. Splash then closes its engine and waits up to 15 s for the native runtime, whose cache flush alone may take up to 6 s. With the default 3 s wait, the switcher would send SIGKILL partway through; `stop_grace: 20` lets Splash finish ([stop grace period](#stop-grace-period)). The wait ends as soon as Splash exits, so a quick stop costs no extra time.

For a manual check on a Mac, start model-switcher with the recipe above and a long `--timeout`, then:

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen3.8-27b-splash","messages":[{"role":"user","content":"Hello"}]}'
curl -N http://127.0.0.1:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen3.8-27b-splash","messages":[{"role":"user","content":"Hello"}],"stream":true}'
```

The first request waits while Splash loads the model. Confirm the reply is real text, the stream ends with `data: [DONE]`, and `/stats` shows prompt and generation speed for the model. Send the same request again: prompt speed should not jump on the cache hit. Check that `Ready ·` and `Done ·` lines appear in the switcher log, and that a swap to another model stops Splash without a `did not exit in 20s, sending SIGKILL` warning. Automated tests use a local fake server and do not run Splash, download models, or need a Mac; this support has not yet been tried on real hardware.

## Basalt

[Basalt](https://github.com/jesdga95/basalt) (an OpenAI- and Anthropic-compatible inference engine with a Python HTTP server) works through the same foreground-process interface. It runs only on NVIDIA Blackwell GPUs (sm_120, or the integrated sm_121 of DGX Spark and RTX Spark machines) with an R580 or newer driver and CUDA 13 cuBLAS, so the switcher must run on that machine. This integration targets Basalt release `v0.9.0` (tag `e013a79`, 2026-12-18); newer releases may differ. Install it with its own instructions (a release archive plus `uv sync`, or a source build); either gives a folder with `bin/basalt` and the server's `.venv`. Basalt is not a model-switcher dependency.

```yaml
qwen4-35b-basalt:
  cmd: "basalt serve /path/to/models/Qwen4-35B-A3B-NVFP4.basalt --alias qwen4-35b-basalt --port ${PORT}"
  stop_grace: 75
```

Why the recipe looks like this:

- **`basalt serve MODEL.basalt`** — `bin/basalt` is a small launcher: it runs Basalt's machine checks (the same as `basalt doctor`), enters its install folder, and replaces itself with the Python server (same process, so SIGTERM reaches the server). Write the full path, for example `/path/to/basalt/bin/basalt`, if it is not on the switcher's `PATH`. The launcher finds its folder from its own real path, so a symlink on `PATH` should also work (read in the source, not tested). Give the model file by absolute path; a relative one is resolved against the switcher's working folder.
- **`--alias KEY`** — the name Basalt reports in replies and `/v1/models`. With one model, Basalt serves a request whatever its `model` says, so the alias is not needed for routing; it keeps the names consistent. A request with no `model` at all gets Basalt's 404.
- **`--port ${PORT}`** — the switcher assigns the port; Basalt's default is 8080, which would clash with the switcher. Basalt binds `127.0.0.1` by default.
- **No `--config`** — `basalt serve --config FILE` cannot take `--model` or `--alias`, and a config file may list several models for Basalt's own router. The switcher runs one model per process, so name the model on the command line.
- **`stop_grace: 75`** — gives Basalt time to stop its engine; see **Stopping** below.

**Readiness.** Basalt listens before it has checked the model. `GET /health` first answers 503 `{"status": "starting", ...}`, then 200 with `"loaded": false` while the weights load (the default `--health-loading 200`), then 200 with `"loaded": true`. The switcher treats a 200 with `"loaded": false` as still loading, so it waits for `"loaded": true` (`--health-loading 503`, which answers 503 while loading, should work too; not tested). Loading a large model can take minutes. Raise the switcher's `--timeout` (default 60 s) above that time, for example `--timeout 600`.

**Idle memory.** Leave Basalt's own `--idle-unload` and `--idle-sleep` off (the default). The switcher's `--idle-timeout` already stops the whole process; with Basalt's options on, the next request would also wait for Basalt to load or wake the model again (not tried).

**Output and stats.** Chat completions JSON and SSE pass through unchanged, including `: keep-alive` comments, `reasoning_content` deltas, and the final `data: [DONE]`. The finish chunk carries llama.cpp-style `timings` (`prompt_n` is the prompt minus the cached `cache_n`, `predicted_ms` is the engine's decode time) and `usage` (with `prompt_tokens_details.cached_tokens`). With the switcher's automatic `stream_options.include_usage`, the finish chunk's `usage` is `null` and usage comes in its own chunk; a client that sets `include_usage: false` gets usage on the finish chunk. Non-streaming replies carry both on the body. So `/stats` records server-timed prompt and generation speed without extra flags; a reply without `timings` (Basalt leaves them out when the engine reports no time) falls back to the switcher's own stream timing ([accurate speeds](STATISTICS.md#accurate-prompt-and-generation-speed)). `/v1/embeddings` gets Basalt's 501 (not implemented). `/v1/completions`, `/v1/messages`, and `/v1/responses` are passed through but not covered by the tests here.

**Request guards.** Without an API key, Basalt refuses (403) a request whose `Host` is a DNS name it does not know, to guard against DNS rebinding. The switcher sends `127.0.0.1:<port>` as `Host` ([How It Works](ARCHITECTURE.md#how-it-works)), so clients can reach the switcher under any name. Basalt also refuses (403) a `/v1` POST whose browser `Origin` is another site, and one from an allowed page whose `Content-Type` is not JSON (415). The switcher passes `Origin` through unchanged, so a web page on another site that calls the switcher directly needs Basalt's `--cors-origin` or `--allowed-host`, or an `--api-key` (which turns both checks off and must then be sent by every client).

**Logs.** Basalt prints lines that start with `[server] `. A line whose label is `error:` (`[server] error: ...`) is logged as an error, one whose label is `warning:` or the padded `warning` column (`[server] warning: ...`, `[server] warning  low RAM: ...`) as a warning, and every other `[server]` line (`ready`, `weights`, `stopping`, ...) as info. The label must come right after the prefix, in lower case. Python tracebacks have no prefix and are logged as info. The `bin/basalt` launcher's own error lines, printed before the server starts (for example a failed machine check), use a format that was not read, so they may be logged as info. Basalt prints no colours when its output is a pipe.

**Stopping.** On a swap or shutdown, model-switcher sends SIGTERM to the process group. Basalt then prints `[server] stopping (Ctrl+C again to force)`, sends its engine `QUIT` and waits up to 20 s, then terminates it and waits up to 20 s, then kills it and waits up to 20 s more, prints `[server] stopped`, and a 10 s timer ends any thread still busy. That is about 70 s at worst; `stop_grace: 75` covers it ([stop grace period](#stop-grace-period)). The wait ends as soon as Basalt exits, so a quick stop costs no extra time. With a disk conversation cache (`--conversation-cache-disk-mib` other than 0, default off) the `QUIT` wait is 300 s so the engine can write its conversations, about 350 s at worst; raise `stop_grace` to about 355 or accept that a SIGKILL loses that cache. Basalt starts its engine in its own process group, so the switcher's SIGTERM to the group reaches only the server, which stops the engine with `QUIT` as above. On Linux the engine also has `PR_SET_PDEATHSIG = SIGKILL`, so if the switcher has to SIGKILL the server, the kernel kills the engine too (`serve/engine/lifeline.py` at `v0.9.0`; read in the source, not tested).

For a manual check on real hardware, start model-switcher with the recipe above and a long `--timeout`, then:

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen4-35b-basalt","messages":[{"role":"user","content":"Hello"}]}'
curl -N http://127.0.0.1:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen4-35b-basalt","messages":[{"role":"user","content":"Hello"}],"stream":true}'
```

The first request waits while Basalt checks and loads the model. Confirm the reply is real text, the stream ends with `data: [DONE]`, and `/stats` shows prompt and generation speed for the model. Check that `[server] ready` and `[server] weights  loaded` lines appear in the switcher log, and that a swap to another model stops Basalt without a `did not exit in 75s, sending SIGKILL` warning. Automated tests use a local fake server and do not run Basalt, download models, or need a GPU; this support has not yet been tried on real hardware.

## Sushi

[Sushi](https://github.com/beamivalice/sushi) (an OpenAI- and Anthropic-compatible model server with its own Metal engine) works through the same foreground-process interface. It runs only on Apple silicon (M1 or newer) with macOS 26.2 or later, so the switcher must run on that Mac. This integration targets Sushi release `v2.0.0` (tag commit `c9c2d70`, 2026-12-31); newer releases may differ. Install it with its own instructions (for example `brew install beamivalice/tap/sushi`); Sushi is not a model-switcher dependency. What this section says about Sushi was read in its docs and source, not tried on real hardware.

```yaml
qwen4-35b-sushi:
  cmd: "sushi serve --model /path/to/Qwen4-35B-A3B-Sushi-STQ-2.25bpw --alias qwen4-35b-sushi --port ${PORT} --log-file off"
  stop_grace: 60
```

Why the recipe looks like this:

- **`sushi serve --model DIR`** — serves one model folder (a pack). `sushi pull` stores packs under `~/.sushi/models`; give the absolute path. Write the full path to `sushi` (for example `/opt/homebrew/bin/sushi`) if it is not on the switcher's `PATH`.
- **`--alias KEY`** — must equal the config key, the name clients send. The switcher forwards the request body unchanged, and Sushi answers 404 `model_not_found` for other names, including the pack's own name once an alias is set. (It also accepts an empty name, `sushi`, and the pack's path.)
- **`--port ${PORT}`** — the switcher assigns the port; Sushi's default is 12345. Sushi binds `127.0.0.1` by default.
- **`--log-file off`** — Sushi otherwise also writes `~/.sushi/logs/sushi-<port>.log`. The switcher picks a new port at each start, so those files would pile up. The same lines still reach the switcher's log.
- **`stop_grace: 60`** — gives Sushi time to close connections and unload; see **Stopping** below.

**Readiness.** Sushi listens while the model loads. `GET /health` answers 503 `{"status": "loading"}` until the model is ready, then 200 `{"status": "ok"}`, so the existing readiness check works unchanged. Loading a large model can take minutes. Raise the switcher's `--timeout` (default 60 s) above that time, for example `--timeout 600`. If the load fails, Sushi logs the reason and exits with code 1. The switcher does not notice that exit: the waiting request gets a 504 only when `--timeout` runs out, so look for the error in the switcher's log.

**Idle memory and concurrency.** Leave Sushi's `--idle-evict-secs` off (the default). The switcher's `--idle-timeout` already stops the whole process; with Sushi's option on, the model would be unloaded while the switcher still sees it as loaded. `--max-concurrent` (request slots per model) is 1 unless the flag or Sushi's settings file sets it. With 1, further requests wait in Sushi's queue; raise it to serve several at once.

**Memory and disk.** Add Sushi's memory flags to `cmd` if the model needs them:

- `--memory-budget-gb N` — total RAM budget in GiB for a model that streams its experts from the SSD: weights, expert cache, scratch space, and planned KV cache. Sushi's own example for this model on a 16 GB Mac uses `--memory-budget-gb 10` with several other flags.
- `--weight-budget-gb N` — limits only the weights, expert cache, and scratch space. It can be combined with `--memory-budget-gb` and must not be larger.
- `--prefix-cache-disk SIZE` — Sushi keeps a prompt prefix cache on the SSD by default, under `~/.sushi/kv-cache`. Its default limit depends on the context size and free space and is at most 20 GiB. Set a size such as `10GB` to change the limit, or `off` to disable the cache.

**Output and stats.** Chat completions JSON and SSE pass through unchanged, including `: keepalive` comments, `reasoning_content` deltas, and the final `data: [DONE]`. Non-streaming replies carry `usage` and `timings`. A chat stream carries them only with `stream_options.include_usage`, which the switcher adds by itself, in a `choices: []` chunk before `data: [DONE]`; a client that sets `include_usage: false` gets neither, so that stream adds no token counts or speeds.

- **Prompt speed** is Sushi's own time for the uncached part of the prompt, worked out from `prompt_n` and `cached_n` ([the rule](STATISTICS.md#accurate-prompt-and-generation-speed)). A fully cached prompt adds no prompt speed.
- **Generation speed** is `timings.predicted_n` ÷ `timings.predicted_ms`. Whether `predicted_ms` leaves out the first token is not known; if it does, short replies read slightly too fast.
- **Live speed** follows `sushi:generation_tokens_live` from Sushi's `/metrics`. With `--no-metrics` it is an estimate from the streamed chunks ([how it works](STATISTICS.md#statistics)).
- **`/v1/completions`** streams carry usage but no `timings`, so their speeds use the switcher's own timing ([accurate speeds](STATISTICS.md#accurate-prompt-and-generation-speed)).

`/v1/embeddings` is not served (404). `/v1/messages` and `/v1/responses` are passed through but not covered by the tests here.

**Request guards.** Sushi does not check the browser `Origin` on `/v1/chat/completions`, `/v1/completions`, or `/v1/messages`. With automatic switching off (the default), a web page on another site can normally send JSON requests to them through the switcher only while Sushi is the running model: the browser first sends an `OPTIONS` preflight that names no model, and with no model running the switcher answers it with 400 and no CORS headers, so the browser stops there. While Sushi runs, the switcher forwards the preflight and Sushi allows any site (read in Sushi's source, not tested). Load the model first, for example on `/control`. In multi-engine mode this needs Sushi to be the only running engine.

Sushi's admin routes (such as `/v1/settings` and `/v1/load-model`) and its WebSocket connections are not supported through the switcher; use them on Sushi directly.

**Logs.** Sushi's lines have no level and no common prefix, so the switcher recognises a fixed list of `v2.0.0` texts:

- **Errors:** a failed load (`[scheduler] model load failed: ...`, `[registry] load failed for model id=...`, `Refusing to load ...: ...`, `[load] ... is not loaded: ...`, `[load] ...: unsupported model format. ...`, `cannot read the model at ...`, `failed to load tokenizer from ...`, an `--alias` conflict), a failed request (`[slot] request N failed (...)`, `  -> error: ...`, `  -> streaming error: ...`, `  -> <ErrorName>` when the name is a compound one such as `OutOfMemory`, `[scheduler] decode tick failed: ...` and its `[batched]`, `[mtp]`, and `[hosted]` forms, `[scheduler] decode aborted: MLX failure ...` and its batched form, `[scheduler] finish suppressed: ...`), and connection errors (`poll error: ...`, `accept error: <ErrorName>` with or without ` (no census: <ErrorName>)`, `conn thread args alloc failed: ...`, `spawn conn thread failed: ...`).
- **Warnings:** `[http] 413: ...`, `[http] 431: ...`, `[http] connection cap reached ...`, `[http] a connection's writes stay unbounded: ...`, `<METHOD> <path> -> 400 (...)` (any 4xx or 500), `  -> 500 (...) while resolving model`, and `shutdown: N connection thread(s) ... still active after ...`.

A line that starts with `error:` or `warning:` gets that level by the general rule. Any other line not listed here stays info, even if Sushi means it as an error or warning (for example `[loop-stop]`, `[engine] recovered ...`, or `  -> ` with a one-word error name). The line Sushi logs when it runs out of file descriptors may stay info too: its text was not in the source files read.

**Stopping.** On a swap or shutdown, model-switcher sends SIGTERM to the process group. Sushi then cancels running requests, waits up to 35 s for connections to close, and unloads the model. The unload has no time limit in Sushi, so `stop_grace: 60` is those 35 s plus a margin chosen by judgement, not measured; a longer stop still ends in SIGKILL ([stop grace period](#stop-grace-period)). The wait ends as soon as Sushi exits, so a quick stop costs no extra time. If connections are still open after 35 s, Sushi logs the `shutdown:` warning and exits with code 1. While the model is still loading, Sushi has no SIGTERM handler yet, so SIGTERM ends it at once.

For a manual check on a Mac, start model-switcher with the recipe above and a long `--timeout`, then:

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen4-35b-sushi","messages":[{"role":"user","content":"Hello"}]}'
curl -N http://127.0.0.1:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen4-35b-sushi","messages":[{"role":"user","content":"Hello"}],"stream":true}'
```

The first request waits while Sushi loads the model. Confirm the reply is real text, the stream ends with `data: [DONE]`, and `/stats` shows prompt and generation speed for the model. Send a long prompt twice: prompt speed should not jump on the cache hit. During a long reply, **Live t/s** should move steadily. Check that a swap to another model stops Sushi without a `did not exit in 60s, sending SIGKILL` warning. Automated tests use a local fake server and do not run Sushi, download models, or need a Mac; this support has not yet been tried on real hardware.
