# 03 — Stage Gates (G0–G5) and Engineering Guardrails

Progress through `G0`–`G5` sequentially. Record every gate transition and sealed TOA object hash in `STATE.yaml`. Do not skip gates unless the human owner explicitly approves a scoped target (for example, a pre-layout study ending at `G3`) in `PROJECT_BRIEF.md`.

## 1. Stage Gates & Machine-Checkable Exit Criteria

| Gate | Name | Mandatory Machine-Checkable Exit Criteria |
| --- | --- | --- |
| **G0** | Brief & PDK Alignment | `bootstrap.py doctor --json` returns `ok: true`; `python scripts/check_project.py` passes with `0` errors; `PROJECT_BRIEF.md` and `specs/targets.yaml` reviewed by human; PDK devices, corners, `W/L/nf` convention, and layer map verified (`pdk.py check` or brief log). |
| **G1** | Behavioral Model & Frozen `ifc` | System budgets and behavioral models committed under `models/`; every block and top-level `ifc` object includes `ifc.yaml` plus a port-matched `symbol.rnl`, is sealed, and passes `toa ifc check` / `toa --json verify --types` with `0` errors and `0` warnings. |
| **G2** | Block Pre-Sim & RNL Schematics | Every block `ckt` (`form: transistor`) has **zero ideal DUT devices**; every `ckt` (`form: transistor`) and every `tbn` SPICE/Spectre testbench netlist includes `@RNL` schematics (with `tbn` instantiating the DUT's `ifc` symbol alongside stimuli/loads, using explicit coordinates or optional `rnl solve` plus `@AS` semantic annotations); cross-object `tbn` + `ifc/symbol.rnl` + `ckt` schematics pass `toa export rnl` (Format 3 `library.rnl.json`) + `rnl check --manifest library.rnl.json --offline` with `0` errors, `0` violations, `0` warnings and hierarchical drill-down (frozen TOA 0.3 keeps `toa-tbn` unchanged and delegates cross-object RNL validation to `toa export rnl` + `rnl check --manifest`; `python scripts/check_project.py --strict-rnl` passes); block `tbn`/`tpl` verified; nominal + corner pre-sim `evd` objects sealed and traced in `STATE.yaml`. |
| **G3** | Top-Level Pre-Sim, PVT & MC | Top-level composition `ckt` sealed; full PVT corner sweep (`evd` `kind: sim`) and Monte Carlo (`evd` `kind: mc`, stats fixed with `toa evd check --fix`; note `toa >= 0.3.3` emits non-blocking `W_TPL_MC_SPICE` when a SPICE `tbn` pairs with `statistics`) sealed; all `must` metrics in `specs/targets.yaml` meet spec or carry human-approved waivers. |
| **G4** | Laylark Layout, Assertions & DRC/LVS | All `lay` objects authored in Laylark 0.2 (`.lyk`) and sealed (using concrete `uses: {pdk: lay_<pdk_hash>}` from `pdk.json -> toa.laylark_tech` on open PDKs `mock*`/`sky130A`/`gf180mcuD`/`ihp_sg13g2`, or Mode B `uses: {pdk: external}` on commercial NDA PDKs / cross-process portable templates; `frontend/models/`, `verification/`, and `callbacks/` stay in `plain-analog-pdk/1` and `dependencies.file`, not `doc`); `laylark build --config eval-config.json --out-dir out --check --check-level full --fail-on violation,unchecked --json` (adding `--production` when `pdk.maturity: release`, or marking `@pdk` `"maturity": "placeholder"` on synthetic mock PDKs) and offline `laylark assert out/layout.gds out/check-evidence.json --check-level full --fail-on violation,unchecked --json` report `completed: true`, `0` violations, `0` unchecked; DRC and LVS signoff (`pa-verify` across `mock180`–`mock28` and zero-Magic `sky130A`/`gf180mcuD`/`ihp_sg13g2`, or configured remote Calibre runner) pass cleanly on final GDS. |
| **G5** | PEX Post-Sim & Evidence Signoff | Post-layout RC netlist extracted via `pa-verify pex` (`verification/pex/stack.json`, e.g., `python scripts/run_flow.py verify --kind pex --pex-mode rc` or `--kind all`) or remote `seancer` (`layout.calibre-pex@1`) and packaged as `ckt` (`form: extracted`) with `toa.yaml -> references.toa` pointing to the source pre-layout `ckt` and `lay`; parasitic-extracted post-layout simulations sealed as `evd` records across critical corners; `toa --json evd compare` pre- vs post-sim deltas reviewed; final evidence-backed spec comparison report written under `reports/`; `toa --json source LIBDIR --publish --to ADDRESS --base DIR -n` disclosure preview approved by human. |

## 2. Analog IC Anti-Cheating Guardrails

These rules prevent silent electrical invalidation and benchmark gaming:

1. **Zero Ideal Devices Inside DUT (`G2+`)**: A `ckt` object marked `form: transistor` must contain only PDK devices and hierarchical subcircuits composed of PDK devices. Ideal voltage/current sources (`V`/`I`), controlled sources (`E`/`G`/`F`/`H`/`B`), ideal resistors/capacitors/inductors, ideal switches, or Verilog-A/behavioral blocks are forbidden inside the DUT. Ideal stimuli, bias supplies, and capacitive/resistive test loads live exclusively in `tbn`.
2. **Immutable Verification Harness**: Never loosen `tbn` load capacitance, input swing, settling window, or `tpl` metric requirements to make a failing circuit pass without an explicit, dated human decision in `PROJECT_BRIEF.md`.
3. **Zero Hand-Typed Metrics**: Never type simulated gain, bandwidth, phase margin, current, offset, or yield directly into `STATE.yaml` or `reports/` from ad-hoc logs or estimation. Every reported figure must come from a sealed `evd_<40-hex>` built from an official `kind: "run"` directory whose SHA-256 checksums were verified by `toa evd new`. Because `scripts/run_flow.py sim` writes `toa-run.json` under `runs/<run_id>/assemble`, pass `-w toa-lib` when running `toa evd new` from the repository root (for example, `toa evd new runs/<run_id>/assemble -w toa-lib -o toa-lib`) to resolve the test reference cleanly and avoid `W_EVD_TEST`.
4. **No Suppressed Checks**:
   - In RNL 0.4, never apply `priority="disabled"` to a semantic structure (`@AS $DIFFERENTIAL_PAIR_N`, `$CURRENT_MIRROR_P`, etc.) to hide a violation; fix the circuit or roles instead.
   - In Laylark 0.2, never waive broad layers or whole cells. Every `waiver(...)` must state a concrete reason, bind a narrow `region` or `path`, specify a small `max_hits`, and be reported explicitly in the G4 audit.
5. **No Silent Subcell Skips**: Default `laylark build --check` uses `--check-level auto`, which can skip subcell assertions and still return exit `0` on violations. G4 requires `--check-level full --fail-on violation,unchecked` plus offline `laylark assert`.
6. **Non-Mutating LVS CDL & Device-Map Translation**: Some external PDKs model transistors or multi-terminal high-voltage/passive devices as macro-model subcircuits (`X... <macro_model>`) in simulation while LVS decks expect either single-letter primitives (`M`/`R`/`D`/`C`) or renamed `X` subcircuit macro calls (`X... <lvs_subckt>`) in SPICE or CDL netlists. Never mutate the sealed `ckt` netlist or maintain a hand-edited parallel LVS netlist, and keep Spectre simulation staging cleanly decoupled from LVS CDL translation. Run `scripts/run_flow.py verify --lvs-format spice|cdl` with an optional declarative `verification/lvs/device_map.json` (auto-discovered from project or PDK, or passed via `--device-map`) that translates only the assembled run-local LVS netlist (`X -> M/R/D/C` or `X -> X`, never clobbering user `.subckt` definitions):
   ```json
   {
     "schema": "plain-analog-lvs-device-map/1",
     "mappings": {
       "nmos_macro": {
         "prefix": "M",
         "lvs_device": "nmos_lvs",
         "terminals": 4,
         "drop_params": ["sa", "sb"],
         "rename_params": {"wr": "w", "lr": "l"}
       },
       "hv_mos_macro": {
         "prefix": "X",
         "lvs_device": "hv_mos_lvs",
         "terminals": 4,
         "drop_params": ["sa", "sb"]
       }
     }
   }
   ```
7. **Clean Packaging of `form: extracted` Parasitic `ckt` Objects (`G5`)**: When packaging a post-layout PEX netlist into a TOA `ckt` (`form: extracted`):
   - Inline `.pex` / `.pxi` subcircuit body fragments directly inside the packaged netlist rather than leaving top-level `.pxi` fragments as standalone files, and align the `.subckt` pin order exactly with the frozen `ifc.yaml` port order (keeping model/corner selection in `tpl`, never inside `ckt`).
   - Keep the **same `ifc_<40-hex>`** as the source pre-layout `ckt`, **never** copy pre-layout `* @RNL` records into the extracted netlist, and **never** put the source pre-layout `ckt` in `toa.yaml -> base` (which breaks `latest` version-evolution semantics) or `dependencies.toa` (which causes `toa fetch -r` to pull the entire pre-layout and layout dependency tree).
   - Record the source pre-layout schematic circuit and source layout uniformly in `toa.yaml -> references.toa` using `{object, note}` entries:
     ```yaml
     references:
       toa:
       - {object: ckt_<pre_layout_40_hex>, note: source pre-layout schematic circuit}
       - {object: lay_<source_layout_40_hex>, note: source layout for parasitic extraction}
     ```
   - **Layer separation**: `toa export rnl` remains strictly faithful to the actual netlist of each `ckt` without silent substitution; higher-level browsers (such as TOA Viewer) use `references.toa` together with the shared `ifc` to mark `form: extracted` explicitly and offer navigation to the readable source pre-layout schematic (without attempting to render parasitic R/C elements).
8. **Strict Signoff Provenance (`--signoff`, `G4`–`G5`)**: Direct `--schematic` runs remain available for exploratory debug (`provenance.reference_origin: "direct_schematic_exploratory"`), but signoff LVS/PEX runs should pass `--signoff --lay lay_<40-hex> --ckt ckt_<40-hex> --gds <layout.gds> --top <cell>` to `scripts/run_flow.py verify`. `--signoff` rejects direct `--schematic` inputs, verifies GDS digests against checked build + offline `laylark assert` replay evidence (`completed: true`, `0` violations, `0` unchecked), resolves `--top` through its exact `output_root -> logical_root -> gen_id -> master -> cell_source` binding in `lay.yaml` against `--ckt` and its `ifc`, derives one mapped CDL shared by LVS and PEX, and separates `handoff_status`, `job_status`, and `lvs_verdict` in `verify-summary.json`.

## 3. Compute, Scheduling, and Safety Guardrails

1. **Smoke Test Before Sweeps**: Always run and inspect a single nominal corner (`tt`, `27 C`) smoke simulation and confirm DC operating points and convergence before launching multi-corner PVT grids or Monte Carlo ensembles.
2. **Idempotent Isolated Run Directories & Project-Root `workspace.source.jsonl`**: Write every assembled run (`toa-run.json`, `eval-config.json`, netlists, logs, GDS outputs) into a dedicated `runs/<run-id>/` directory outside `toa-lib/`. Place any local untracked `workspace.source.jsonl` strictly at the **project root** (or outside all library directories per TOA 0.3 Spec 5.1)—**never inside `toa-lib/`** (which triggers TOA's `in_library()` sandbox against external PDK sources)—and open the **project root** in TOA Viewer so both `toa-lib/**` and external PDK `library.source.jsonl` includes resolve with zero mount dialogs. Keep Laylark `--out-dir` strictly disjoint from all source, netlist, GDS, and config paths (overlap exits `4`). Never mutate an official `kind: "run"` directory after assembly. Always execute testbench `analyze.py` scripts with `python -B` and `PYTHONDONTWRITEBYTECODE=1` (enforced automatically by `scripts/run_flow.py`) so Python never writes `__pycache__/` inside sealed `tbn_*` directories (which triggers `toa seal` `E_SEAL_CHANGED`).
3. **No Active Polling Loops & Quota/Disk Hygiene**: Never spin in shell `sleep` loops waiting for long local or remote (`seancer`) jobs. `scripts/run_flow.py` defaults `backend: seancer` to a safe non-executing handoff (`status: "handoff"`, exit `2`); pass explicit `--submit` (and optional `--wait <dur>`, `--min-budget-cpu-min <N>`, `--cleanup-raw`) to run a pre-flight `seancer usage` quota check, stage a path-free relative bundle, submit jobs with idempotent `--run-id`, and resume pending handles via `seancer wait` / `seancer events` rather than polling `status`.
4. **Bounded Checker Budgets**: On large hierarchical layouts, pass explicit `--max-occurrences N` and `--max-check-work N` (or set `resource_limits` in `eval-config.json`) on `laylark build --check`, `deliver --check`, or `assert`. If a `resource_abort` (exit `2`) occurs, treat the run as incomplete—never as passing.
5. **Untrusted Object & NDA Discipline**:
   - Never run a fetched `analyze.entry` script or connect to an unapproved TOA host (`--allow-host` / `-y`) without human consent.
   - Never embed absolute host paths in `evd.yaml` (`environment.simulator.command` must use relative run-directory paths only).
   - Never commit proprietary PDKs, credentials, raw waveforms, or local handoff files.
