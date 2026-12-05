# Report — Strata provider switched from Swift 1.5 to Qwen4 35B

## Item: Point the local Strata provider at the Qwen4 35B setup (Swift 1.5 is retired)

The add-on still hardcoded the old Swift 1.5 runner: `/mnt/ssd/Strata/strata-swift-abl-iq2_xs.json`,
`/mnt/ssd/Strata/run-swift-abl-iq2_xs.sh`, port 8099, and the model name `swift-1.5-abliterated-iq2_xs`.
Both old files no longer exist on disk; the user now serves Qwen4 35B A3B with
`/mnt/ssd/Strata/run-strata-qwen4.sh` (config `/mnt/ssd/Strata-data/strata-qwen4-35b.json`, port 8087,
model_name `qwen4-35b-a3b`, 131072 context, vision section present).

**Files changed**
- `scripts/addons_core/loopcut/strata.py` — `STRATA_DEFAULT_PORT` 8099→8087, `STRATA_RUNNER_CONFIG` and
  `STRATA_RUN_SCRIPT` to the qwen4 paths, default `model_name` to `qwen4-35b-a3b`, docstring.
- `scripts/addons_core/loopcut/config.py` — `STRATA_BASE_URL` → `http://127.0.0.1:8087/v1` (+ comment).
- `scripts/addons_core/loopcut/settings.py` — STRATA provider description and comment now name Qwen4 35B
  and the new script.
- `loopcut/harness/local_evals/run.py` — `--base-url` default → 8087.
- `loopcut/harness/local_evals/README.md`, `README.md` — port and model branding updated.
- `loopcut/tests/test_settings.py`, `loopcut/tests/test_local_gguf_tool_args.py` — expected URL 8099→8087.
- `loopcut/tests/test_local_ai_and_advanced_suite.py` — port in the discovery assertion, plus a new test.

**Caller**: the Strata provider row in *Preferences › Add-ons › Loopcut* (`settings.PROVIDERS`) feeds
`llm` for every model request when `provider == "STRATA"`; `strata.get_local_runner_info()` /
`test_strata_connection()` back the Test Strata button.

**Tests that prove it**
- New `test_item1b_strata_runner_info_reads_the_qwen4_config`
  (`loopcut/tests/test_local_ai_and_advanced_suite.py`): reads the real on-disk qwen4 config and asserts
  `installed`, `model_name == "qwen4-35b-a3b"`, `max_context == 131072`, the new run-script path exists,
  and `vision_supported`. Written first; failed against the old code (missing config path), passes now.
- `test_strata_preset_runs_on_this_computer_without_a_key` (`loopcut/tests/test_settings.py`) updated to
  the 8087 URL; failed before the change, passes after.
- Both modules plus `test_local_gguf_tool_args` (7) and `test_strata_partial_patch` (7) green.

**Live check**: `http://127.0.0.1:8087/health` answers `{"status": "ok", "model": "qwen4-35b-a3b",
"images": true}` and `/v1/models` lists `qwen4-35b-a3b` — the default now points at a server that is
actually running.

**check.sh last line**: see below.
