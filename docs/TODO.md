# TODO

## NEXT

## DISCOVERED

- [P-20261228-05] src/health.py:19 parses `/health` replies without catching RecursionError; a 200 reply nested too deep fails the model load with 500 `model_start_failed` instead of counting as ready like other non-JSON (reproduced, see `artifacts/P-20261116-14/reviewer-05-probe.txt`)
- [P-20261228-03] JSON with an integer over 4300 digits raises a plain ValueError that src/proxy.py:190,273,357 and src/swapper.py:721 don't catch (requests and upstream replies); found by P-20261116-14
- [P-20261220-13] CLI has no `--verbose`/`--quiet`; logging is fixed at INFO (src/cli.py); found by P-20260612-04 (see `artifacts/P-20260612-04/plan.md` § Inspect)
- [P-20261220-12] docs/CONFIGURATION.md Basalt launcher line still explains `exec` as "so SIGTERM reaches the server"; TabbyAPI/TensorFold now say tracked pid/exit code (see `artifacts/P-20261006-02/plan.md` § Independent review)
- [P-20261219-02] Basalt log gaps: `bin/basalt` launcher error lines (basalt::log::error) and `engine_echo` lines were not read at v0.9.0, so they may log as info (see `artifacts/P-20261219-01/plan.md` § Independent review 1)
- [P-20261114-02] Engine live-rate minors: an unexpected poll error stops polling until the next decode (restart clears samples); over-cap /metrics body re-read each second after a good probe (notes: artifacts/P-20261114-02/notes.md) (see `artifacts/P-20261114-01/plan.md`)
- [P-20261005-03] Backend log-level minors (owner decision for Strata): Strata lower-case `error:` logs as info; TabbyAPI with FORCE_COLOR loses levels (ANSI not stripped); Splash `Template error ·` as INFO; SIGKILL warning `%ds` truncates fractional stop_grace (notes: artifacts/P-20261005-03/notes.md)
- [P-20260929-07] Client disconnect before `prepare()` (while waiting for upstream headers) is still recorded as `502` with the "(pre-prepare)" label, not `client_disconnect`; also no switcher-side stall detection for relayed clients (see `artifacts/P-20260929-06/plan.md`)
- [P-20260929-04] Stats parsing edge cases: server decode time > wall time clamps the interval; later 0/0 `timings.predicted_*` replaces a good pair; function_call/refusal-only streams get no TTFT; TabbyAPI zero-output `prompt_progress`+finish chunk skips one TTFT (notes: artifacts/P-20260929-04/notes.md)
- [P-20260927-02] Real-hardware smoke checks (docs/CONFIGURATION.md manual checks): TabbyAPI (GPU), Strata (GPU, stop_grace 25), TensorFold (Mac/CUDA, stop_grace 130, CUDA keys), Splash (Apple silicon), Basalt (Blackwell GPU, stop_grace 75); prompt/gen speed on llama.cpp, SGLang, TabbyAPI (vLLM already server-timed on dgx1) (notes: artifacts/P-20260927-02/notes.md)
