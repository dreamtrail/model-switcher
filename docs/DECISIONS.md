# Decisions

Complete decision records, grouped by topic. Records remain in their original relative order within each page; the index below preserves their overall chronology.

- [Archive before P-20260925](decisions/archive.md): original architecture, backend, metrics, switching, and control API decisions.
- [Statistics and dashboard decisions](decisions/stats.md): recent metrics, dashboard, and matching control-panel presentation.
- [Backend and runtime decisions](decisions/runtime.md): recent backend integration, proxy behavior, variants, config reload, and multi-engine mode.

## Record index

- [P-20260612-01 — Model Switcher](decisions/archive.md#p-20260612-01--model-switcher)
- [P-20260829-01 — NInfer Compatibility](decisions/archive.md#p-20260829-01--ninfer-compatibility)
- [P-20260913-01 / P-20260913-02 — Statistics & Token Metrics](decisions/archive.md#p-20260913-01--p-20260913-02--statistics--token-metrics)
- [P-20260913-05 / P-20260914-01 — SSE Buffer Cap & Cache Hit Rate](decisions/archive.md#p-20260913-05--p-20260914-01--sse-buffer-cap--cache-hit-rate)
- [P-20260916-01 — SGLang Compatibility](decisions/archive.md#p-20260916-01--sglang-compatibility)
- [P-20260918-01 — Pending Load Supersession (Superseded)](decisions/archive.md#p-20260918-01--pending-load-supersession-superseded)
- [P-20260918-02 — Configurable Quick Switching](decisions/archive.md#p-20260918-02--configurable-quick-switching)
- [P-20260918-05 — Maximum Aggregate Generation Throughput](decisions/archive.md#p-20260918-05--maximum-aggregate-generation-throughput)
- [P-20260923-01 — Same-Listener Control Panel and Runtime API](decisions/archive.md#p-20260923-01--same-listener-control-panel-and-runtime-api)
- [P-20260925-01 — Simplified Stats Dashboard](decisions/stats.md#p-20260925-01--simplified-stats-dashboard)
- [P-20260925-04 — Average Aggregate Speed and Token Totals](decisions/stats.md#p-20260925-04--average-aggregate-speed-and-token-totals)
- [P-20260926-01 — Live (Estimated) Generation Rate](decisions/stats.md#p-20260926-01--live-estimated-generation-rate)
- [P-20260926-02 — Control Panel Matches the Stats Dashboard](decisions/stats.md#p-20260926-02--control-panel-matches-the-stats-dashboard)
- [P-20260926-04 — Live Generation Rate: Busy Time and Calibration](decisions/stats.md#p-20260926-04--live-generation-rate-busy-time-and-calibration)
- [P-20260927-01 — TabbyAPI Compatibility](decisions/runtime.md#p-20260927-01--tabbyapi-compatibility)
- [P-20260929-01 — Server-timed prompt speed](decisions/stats.md#p-20260929-01--server-timed-prompt-speed)
- [P-20260929-03 — Server-timed generation speed](decisions/stats.md#p-20260929-03--server-timed-generation-speed)
- [P-20260929-06 — Client disconnect handling](decisions/runtime.md#p-20260929-06--client-disconnect-handling)
- [P-20260930-01 — Prompt vs generation time split](decisions/stats.md#p-20260930-01--prompt-vs-generation-time-split)
- [P-20260930-02 — Utilized (busy) time](decisions/stats.md#p-20260930-02--utilized-busy-time)
- [P-20260930-03 — Loads replace Swaps on the page](decisions/stats.md#p-20260930-03--loads-replace-swaps-on-the-page)
- [P-20261005-01 — Strata Compatibility](decisions/runtime.md#p-20261005-01--strata-compatibility)
- [P-20261005-04 — TensorFold Compatibility](decisions/runtime.md#p-20261005-04--tensorfold-compatibility)
- [P-20261013-01 — Model variants](decisions/runtime.md#p-20261013-01--model-variants)
- [P-20261013-02 — Remember the chosen variant across restarts](decisions/runtime.md#p-20261013-02--remember-the-chosen-variant-across-restarts)
- [P-20261013-04 — Reload config without restart](decisions/runtime.md#p-20261013-04--reload-config-without-restart)
- [P-20261013-07 — Variant and reload minors, SIGHUP reload](decisions/runtime.md#p-20261013-07--variant-and-reload-minors-sighup-reload)
- [P-20261013-10 — Programs given by path](decisions/runtime.md#p-20261013-10--programs-given-by-path)
- [P-20261027-01 — Splash Compatibility](decisions/runtime.md#p-20261027-01--splash-compatibility)
- [P-20261028-03 — Automatic switching off by default](decisions/runtime.md#p-20261028-03--automatic-switching-off-by-default)
- [P-20261114-01 — Live Generation Rate: Engine Counter and 5 s Window](decisions/stats.md#p-20261114-01--live-generation-rate-engine-counter-and-5-s-window)
- [P-20261116-03 / P-20261116-06 — Prompt tok, PP %, loaded dot, 84rem /stats](decisions/stats.md#p-20261116-03--p-20261116-06--prompt-tok-pp--loaded-dot-84rem-stats)
- [P-20261219-01 — Basalt Compatibility](decisions/runtime.md#p-20261219-01--basalt-compatibility)
- [P-20261220-02 — Multi-engine mode](decisions/runtime.md#p-20261220-02--multi-engine-mode)
- [P-20261228-04 — Per-model idle timeout](decisions/runtime.md#p-20261228-04--per-model-idle-timeout)
- [P-20261231-01 — Sushi Compatibility](decisions/runtime.md#p-20261231-01--sushi-compatibility)
