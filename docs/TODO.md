# TODO

## NEXT

- [P-20270101-02] Hygiene(refactor): split docs/CONFIGURATION.md (562 lines, 57.7 KB), for example by moving the backend recipes to their own page; repair links and the docs checks in tests/test_*_compat.py

## DISCOVERED

- [P-20270101-01] An engine that exits while loading is not noticed: src/health.py wait_for_ready only polls /health, so the client waits the whole `--timeout` and gets 504 instead of a quick error; affects every backend (found by P-20261231-01)
- [P-20270101-03] Sushi docs minors (docs/CONFIGURATION.md § Sushi): not stated that `/v1/responses/compact` and `/v1/responses/{id}` refuse browser pages (403), nor how to find Sushi's port for direct use (log line `Starting ... on port N`) (see `artifacts/P-20261231-01/plan.md` § Repair 2)
- [P-20261228-06] Huge but parseable numbers in a model server's usage/timings break the statistics math: a good reply becomes HTTP 500 (src/stats_records.py:183) and the stats snapshot can raise (notes: artifacts/P-20261228-06/notes.md)
- [P-20261228-07] JSON handling minors: `/health` with an odd charset raises LookupError (src/health.py:19); `1e999` in a streaming request is forwarded as `Infinity`; RecursionError gaps on older Python (notes: artifacts/P-20261228-07/notes.md)
- [P-20261220-13] CLI has no `--verbose`/`--quiet`; logging is fixed at INFO (src/cli.py); found by P-20260612-04 (see `artifacts/P-20260612-04/plan.md` § Inspect)
- [P-20261220-12] docs/CONFIGURATION.md Basalt launcher line still explains `exec` as "so SIGTERM reaches the server"; TabbyAPI/TensorFold now say tracked pid/exit code (see `artifacts/P-20261006-02/plan.md` § Independent review)
- [P-20261219-02] Basalt log gaps: `bin/basalt` launcher error lines (basalt::log::error) and `engine_echo` lines were not read at v0.9.0, so they may log as info (see `artifacts/P-20261219-01/plan.md` § Independent review 1)
- [P-20261114-02] Engine live-rate minors: an unexpected poll error stops polling until the next decode (restart clears samples); over-cap /metrics body re-read each second after a good probe (notes: artifacts/P-20261114-02/notes.md) (see `artifacts/P-20261114-01/plan.md`)
- [P-20261005-03] Backend log-level minors (owner decision for Strata): Strata lower-case `error:` logs as info; TabbyAPI with FORCE_COLOR loses levels (ANSI not stripped); Splash `Template error ·` as INFO; SIGKILL warning `%ds` truncates fractional stop_grace (notes: artifacts/P-20261005-03/notes.md)
- [P-20260929-07] Client disconnect before `prepare()` (while waiting for upstream headers) is still recorded as `502` with the "(pre-prepare)" label, not `client_disconnect`; also no switcher-side stall detection for relayed clients (see `artifacts/P-20260929-06/plan.md`)
- [P-20260929-04] Stats parsing edge cases: server decode time > wall time clamps the interval; later 0/0 `timings.predicted_*` replaces a good pair; function_call/refusal-only streams get no TTFT; TabbyAPI zero-output `prompt_progress`+finish chunk skips one TTFT (notes: artifacts/P-20260929-04/notes.md)
- [P-20260927-02] Real-hardware smoke checks (docs/CONFIGURATION.md manual checks): TabbyAPI (GPU), Strata (GPU, stop_grace 25), TensorFold (Mac/CUDA, stop_grace 130, CUDA keys), Splash (Apple silicon), Basalt (Blackwell GPU, stop_grace 75), Sushi (Apple silicon, stop_grace 60); prompt/gen speed on llama.cpp, SGLang, TabbyAPI (vLLM already server-timed on dgx1) (notes: artifacts/P-20260927-02/notes.md)
