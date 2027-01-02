# 00 — Toolchain, Formats, and Setup

This document defines the composable plain-text toolchain, single-source-of-truth rules, exact CLI invocations, and procedures for mounting external PDKs or remote execution backends.

## 1. Composable Plain-Text Chain

PlainAnalog links independent open formats rather than a monolithic binary database:

| Layer | Format / Tool | Role |
| --- | --- | --- |
| Library & Provenance | [**TOA 0.3**](https://true-openaccess.github.io/toa/) (`toa 0.3.4` + 9 type tools · [`true-openaccess/toa`](https://github.com/true-openaccess/toa)) | Content-addressed objects (`ifc`, `ckt`, `tbn`, `tpl`, `evd`, `adp`, `doc`, `lib`, `lay`) and reproducible handoffs (`toa-run.json`) |
| Schematic Annotation | [**RNL 0.4**](https://rich-netlist.github.io/rnl/) (`rnl 0.7.2`, bundling all 14 new RNL 0.4 standard symbols out of the box for `pdks v0.6.2`, paired with `rnl-viewer 0.7.3` · [`rich-netlist/rnl`](https://github.com/rich-netlist/rnl)) | Schematic symbols, `@AS` circuit semantics, placement, and routing stored inside SPICE/Spectre netlist comments |
| Layout Generation | [**Laylark 0.2**](https://layout-lark.github.io/laylark/) (`laylark 0.2.4` · [`layout-lark/laylark`](https://github.com/layout-lark/laylark)) | Layout authoring tool (`.lyk`): deterministic rational-coordinate generators, GDSII export, design-intent assertions, and headless PNG/SVG rendering |
| Execution Engines | `ngspice` (47+, with built-in OSDI plugins `psp103`, `psp103_nqs`, `r3_cmc`, `mosvar` and auto-exported `NGSPICE_OSDI_DIR` across all 5 platforms), `pa-verify` (`0.2.0` — headless DRC/LVS via `klayout.db` & zero-Qt `strmrun` Ruby decks for `sky130A`/`gf180mcuD`/`ihp_sg13g2`, plus 2.5D RC `pex`), [**Seancer**](https://many-question.github.io/seancer/) (`0.4.4`, paired with `server/v0.3.7` structured PSF waveform integrity verification · [`many-question/seancer`](https://github.com/many-question/seancer)), or `custom` | Swappable circuit simulation, headless DRC/LVS verification, and post-layout RC parasitic extraction backends declared in `project.yaml` |

Install and verify the toolchain with `plain-analog/tools` (`bootstrap.py` emits `plain-analog-doctor/1`; organized into 5 atomic toolboxes: required `plain-core`, plus optional `open-sim`, `open-pv`, `remote-eda`, and `viewers`). Default `--profile core` (`--profile minimal` remains supported as a compatibility alias) installs headless `plain-core`, `open-sim`, `open-pv`, `remote-eda`, and `mock180` automatically with zero overrides:

```sh
# One-command install (Linux/macOS: ./install.sh | Windows PowerShell: .\install.ps1)
./install.sh

# Or invoke bootstrap.py explicitly (CI / custom prefix)
python /path/to/plain-analog-tools/bootstrap.py list-toolboxes
python /path/to/plain-analog-tools/bootstrap.py verify-manifest --json
python /path/to/plain-analog-tools/bootstrap.py install \
  --profile core \
  --prefix "$PLAIN_ANALOG_HOME" --json
python /path/to/plain-analog-tools/bootstrap.py doctor --prefix "$PLAIN_ANALOG_HOME" --json
python scripts/check_project.py --prefix "$PLAIN_ANALOG_HOME"

# Optional modular installs, update checks & incremental upgrades
python /path/to/plain-analog-tools/bootstrap.py install --toolbox plain-core,remote-eda --pdk none
python /path/to/plain-analog-tools/bootstrap.py install --profile full
python /path/to/plain-analog-tools/bootstrap.py check-updates --json
python /path/to/plain-analog-tools/bootstrap.py upgrade --latest
python /path/to/plain-analog-tools/bootstrap.py upgrade --toolbox viewers
```

- **Modular profiles & incremental toolboxes**: `--profile core` *(default; alias `--profile minimal`)* is 100% headless with zero GUI binaries; `--profile full` adds desktop `viewers` (`toa-viewer` `viewer-v0.1.4`, `rnl-viewer` `0.7.3`, `laylark-viewer`) plus `sky130A`, `gf180mcuD`, and `ihp_sg13g2` (`mock180`, `sky130A`, `gf180mcuD`, `ihp_sg13g2`); use `--toolbox plain-core,remote-eda --pdk none` for lightweight commercial-cluster setups, `bootstrap.py check-updates [--json]` + `bootstrap.py upgrade --latest` for online updates (offline users continue updating via newer `-core`/`-full` offline bundles), and `bootstrap.py upgrade --toolbox <id>` to expand an existing prefix incrementally.
- **Release bundle tiers**: `plain-analog/tools` publishes three archive tiers—**`lite`** (lightweight online bootstrapper with SHA-256 verification), **`-core`** (headless air-gapped offline bundle containing all 9 open PDKs from `plain-analog/pdks v0.6.2`—including OpenPDK BSIM4.8.1 5-corner + Spectre `mc`, shared-diffusion multi-finger MOS via the `mf` suite and `spice_nf_um` callback, 82 native `BWP12T` + 21 portable `stdcells/` on `mock180`–`mock28`, standardized RNL 0.4 device and power-pinned logic symbols with automatic 3-terminal/4-terminal MOS selection across all 9 packs, cross-platform `ngspice` OSDI compact-model plugins, and zero desktop viewers), and **`-full`** (complete desktop offline bundle adding all three viewers).

Headless physical verification and 2.5D RC extraction run via **`pa-verify`** (`<prefix>/bin/pa-verify`, supporting synthetic PDKs `mock180`–`mock28` and zero-Magic `sky130A`/`gf180mcuD`/`ihp_sg13g2` via bundled zero-Qt `strmrun`; swappable with Calibre or custom runners in `project.yaml`):

```sh
pa-verify version --json
pa-verify drc --pdk <pdk_dir> --gds runs/<id>/out/layout.gds --top <cell> --json
pa-verify lvs --pdk <pdk_dir> --gds runs/<id>/out/layout.gds --schematic runs/<id>/lvs-ckt/flattened.sp --top <cell> --subckt <subckt> --json
pa-verify pex --pdk <pdk_dir> --gds runs/<id>/out/layout.gds --schematic runs/<id>/lvs-ckt/flattened.sp --top <cell> --out runs/<id>/pex/post_layout.sp --mode rc --json
pa-verify self-test --pdk <pdk_dir> --json
```

Use `python scripts/run_flow.py verify --kind drc|lvs|both|pex|all ...` to dispatch `pa-verify` (or `seancer`) directly against TOA-assembled circuits.

## 2. Single-Source-of-Truth (SSOT) Netlist Rule

- **The SPICE/Spectre netlist inside `ckt` is the sole electrical source of truth.**
- RNL 0.4 records live strictly inside whole-line comments (`* @RNL` in column 1 for SPICE; `// @RNL` or `* @RNL` in Spectre). RNL can never alter a device, parameter, or net connection; if a comment disagrees with the netlist, the netlist wins.
- Downstream layout, LVS, and schematic viewing consume assembled netlists directly from `ckt`:
  ```sh
  toa --json ckt assemble ckt_<40-hex> --relative --format spice -o runs/ckt-out
  ```
- Open a local TOA library in RNL Viewer or check cross-object bindings via Format 3 manifests:
  ```sh
  toa --json export rnl toa-lib -o library.rnl.json -n
  toa --json export rnl toa-lib -o library.rnl.json
  rnl check --manifest library.rnl.json --offline
  ```

## 3. Strict TOA 0.3 Object & YAML Subset Rules

TOA hashes object directories as Git-compatible trees. Violating any rule below breaks verification or sealing:

1. **Repository root**: `.gitattributes` MUST contain `* -text` so Git never converts LF to CRLF.
2. **Object tree hygiene**:
   - Only regular non-executable files (`100644`) and non-empty directories (`40000`); no symlinks or nested objects.
   - Every file/directory name inside an object uses only `A-Z a-z 0-9 . _ -` (1–64 chars), starts with a letter, digit, or `_` (so **no dotfiles** such as `.gitkeep` or `.gitignore` inside any object directory), and does not end with `.`.
   - Every object has `toa.yaml` at top level (with `toa: 1` first) plus its type file `<prefix>.yaml` (except `doc`).
3. **Strict YAML subset** (applies to `toa.yaml` and `<prefix>.yaml`):
   - UTF-8 without BOM, LF (`\n`) line endings only, trailing LF, no trailing spaces, no tabs outside quoted or block scalars.
   - Single document only: no `%YAML` directives, no `---` or `...`, no anchors/aliases/tags.
   - Exactly one space after `:` and `-` when a value follows on the same line (`key: value`, `- item`). Block scalars use only `|` or `|-` (never `>` or `>-`).
   - Floating-point numbers MUST include a decimal point and a signed exponent when scientific notation is used: write `1.0e-9` or `2.0e+7`, never `1e-9` or `1.e-9`.
   - **Always quote** string scalars that start with a digit, `+`, `-`, or `.` (for example `'23.1.0'`, `'2026-12-01'`, `'0123abcd...'`, `'../lib'`) or match YAML 1.1 boolean/null words in any case (`'y'`, `'n'`, `'yes'`, `'no'`, `'on'`, `'off'`, `'true'`, `'false'`, `'null'`).
   - Never leave `TOA-FILL-IN` placeholders when sealing; `toa seal` rejects them even with `-f`.
   - Always write full `<prefix>_<40-hex>` names inside files; abbreviate only in human chat summaries.

## 4. Normative Tool Commands

### TOA 0.3 (`--json` for programmatic calls)

```sh
toa --version --json
toa --offline --no-workspace verify --types --json toa-lib
toa new ifc -o toa-lib --name my-block
toa draft -r tpl_<40-hex> -o toa-lib
toa --json <prefix> check toa-lib/<draft>
toa --json seal -n toa-lib           # Dry-run preview first
toa --json seal toa-lib              # Atomic seal (use -k to keep drafts)
toa --json tpl tests tpl_<40-hex>
toa --json tpl assemble tpl_<40-hex> -t <test> -o runs/<run-id> -k
toa --json evd new runs/<run-id> -o toa-lib
toa --json evd check --fix toa-lib/evd_draft-<tag>
toa --json evd compare evd_<hashA> evd_<hashB>
```

- With `toa >= 0.3.3`, pass repeatable `--rnl-path <pdk>/frontend/symbols` (and `--rnl-path <pdk>/stdcells` if used) on `toa ckt check`, `toa ifc check`, `toa seal`, `toa verify --types`, and `toa check --types`, alongside repeatable `--mount pdk=<laylark_root>` on `toa verify --types` / `toa lay check` (`toa >= 0.3.2`). `scripts/check_project.py` probes `toa --help` and forwards `--rnl-path` and `--mount` automatically when supported.
- On `toa >= 0.3.3`, `toa-tpl check` / `toa seal` emits a non-blocking `W_TPL_MC_SPICE` warning when a SPICE `tbn` is paired with `statistics` (use Spectre or another simulator supporting `statistics` for Monte Carlo plans).

### RNL 0.4

Choose the drawing workflow that best matches your spatial reasoning and circuit complexity—**do not force every file through `rnl solve`**:

- **Explicit coordinate drawing (preferred for models with strong spatial reasoning):** author `@PLACE`, `@ORIENT`, and `@WIRE` directly in the netlist comments alongside `@AS` semantic structure records, then validate and render directly without running the solver:
  ```sh
  rnl check circuit.sp
  rnl render circuit.sp -o runs/rnl-svg
  ```
- **Optional semantic solving:** describe structures, alignment, and routing constraints and run `rnl solve` to fill in open geometry. For small post-solve tweaks, copy only the relevant `@PLACE`/`@ORIENT`/`@WIRE` statements out of the `type="generated"` block into an authored `@RNL` record instead of endlessly tightening solver constraints:
  ```sh
  rnl check circuit.sp
  rnl solve circuit.sp -o runs/rnl-solved
  rnl check runs/rnl-solved/circuit.sp
  rnl render runs/rnl-solved/circuit.sp -o runs/rnl-svg
  ```
- **Library-level cross-object verification (Format 3 manifest):** frozen TOA 0.3 keeps `toa-tbn` unchanged and delegates cross-object `tbn` + `ifc/symbol.rnl` + `ckt` schematic validation to `toa export rnl` + `rnl check --manifest`:
  ```sh
  toa --json export rnl toa-lib -o library.rnl.json
  rnl check --manifest library.rnl.json --offline
  ```
  `toa export rnl` stays strictly faithful to each `ckt`'s real netlist without silent substitution (for `form: extracted` parasitic `ckt` objects, never paste pre-layout `@RNL` into the extracted netlist; link the source pre-layout `ckt` and `lay` via `toa.yaml -> references.toa` as specified in `docs/03-stage-gates-and-guardrails.md`). In TOA Viewer, click **Open RNL** on the `tpl` object (not `tbn` alone) to drill directly from the testbench DUT instance into its bound `ckt` schematic—opening `tbn` alone shows only the `ifc/symbol.rnl` symbol.

Guidelines for both workflows:
- Start every SPICE file using the standard collection with `* @RNL(type="header") { @VERSION("0.4"); @USE-PACKAGE(name="rnl-std-all", version="0.4"); }` after line 1 (the SPICE title).
- **Always include `@AS` semantic annotations** (`$DIFFERENTIAL_PAIR_N`, `$CURRENT_MIRROR_P`, `$BRANCH`, `$MATCHED_MOS`, etc.) in both explicit-coordinate and solver-assisted schematics—including PDKs that instantiate transistors via `X` subcircuit macro calls (paired with `@DEVICE` records or a PDK symbol package passed via `--rnl-path`).
- Fix all **errors, violations, and warnings** until all three counts are `0`. Hints are informational suggestions, not blockers. Pass `--strict-rnl` to `scripts/check_project.py` at **G2+** to enforce `ifc/symbol.rnl` plus `ckt` (`form: transistor`) and `tbn` `@RNL` coverage as errors.

### Laylark 0.2 & Offline Assertion Replay

Assemble from TOA into a fresh run directory outside every input root:

```sh
toa -w workspace.source.jsonl lay assemble lay_<40-hex> --entry main.lyk:main --netlist sch=ckt_<40-hex> -o runs/<run-id> --json
```

Then run Laylark from `runs/<run-id>` with a **disjoint** output directory (overlapping `--out-dir` with any declared root or config exits `4` without writes):

```sh
laylark check --config eval-config.json --deep --json
laylark build --config eval-config.json --out-dir out --check --check-level full --fail-on violation,unchecked --json
laylark assert out/layout.gds out/check-evidence.json --check-level full --fail-on violation,unchecked --json
laylark fmt --check src/main.lyk
laylark --json render eval-config.json --annotate -o out/preview.png
```

> **Why `--check-level full --fail-on violation,unchecked` is mandatory at G4+:** Default `--check-level auto` can skip subcell assertions and still exit `0` when violations occur. Always inspect `completed`, `satisfied`, `violation`, `unchecked`, `waived`, and `skipped_subcell_assertions` separately. For synthetic teaching PDKs (`pdk.maturity: placeholder`, such as `mock180`), mark the mounted `@pdk` root `"maturity": "placeholder"` in `eval-config.json` and omit `--production`; for tapeout PDKs (`pdk.maturity: release`), enable `--production` to reject any transitive placeholder dependency (`E4-10`). Official DRC/LVS is still mandatory for signoff.

> **`scripts/run_flow.py` 5-state exit contract:** `run_flow.py` reports `status` as `verified`, `dry_run`, `handoff`, `unchecked`, or `failed` (plus boolean `verified`). `verified` and `dry_run` exit `0`; `handoff` (default remote `seancer`/`custom` handoff emitted without execution, or a submitted remote job still running when wait budget expires) and `unchecked` (legacy raw batch DRC/LVS fallback exited `0` without structured verdict parsing) return `verified: false`, `ok: false`, and exit `2`; failures exit `1`. Pass `--submit` (and optional `--wait <dur>`) on `sim` or `verify` to explicitly submit `seancer` jobs and fetch verified results.

## 5. Mounting External Read-Only PDKs & Switching Backends

1. **External PDK path & Phase 1 TOA packaging boundary**: Set `pdk.id`, `pdk.maturity` (`placeholder` or `release`), and resolve the read-only local PDK pack outside Git. In Phase 1, only the Laylark technology/device layer of open PDKs (`mock*`, `sky130A`, `gf180mcuD`, `ihp_sg13g2`) is packaged as a sealed TOA `lay_<pdk_hash>` object (`pdk.json -> toa.{laylark_tech, object_path, library_root, label}`, indexed in the single root `<PLAIN_ANALOG_HOME>/pdks/library.source.jsonl`); **`frontend/models/`, `verification/`, and `callbacks/` remain in the `plain-analog-pdk/1` pack and `dependencies.file`**—do not force-seal them into TOA `doc` objects. `scripts/check_project.py` automatically passes `--path <pdk>/frontend/symbols` to `rnl check`, forwards `-w <pdks_root>/library.source.jsonl` (falling back to legacy `<pdk>/toa/library.source.jsonl` or standalone `<pdk>/toa`) to `toa verify --types` when a library references an external concrete `lay_<pdk_hash>`, and `scripts/run_flow.py` scans `<pdk>/frontend/models/**` recursively when building its run-local workspace list (emitting a single-object `source/2` record for standalone unpacked PDKs without a `library.source.jsonl`).
2. **Project-root `workspace.source.jsonl` & TOA Viewer zero-dialog open**: Always place `workspace.source.jsonl` (gitignored) at the **project root**—**never inside `toa-lib/`** (inside a library directory, TOA's `in_library()` sandbox rejects external local PDK sources and `file` lines). Use standard `source/2` `include` records with forward slashes (`/`) and directories in `sources[].local`:
   ```jsonl
   {"toa":"source/2"}
   {"include":"library.source.jsonl","sources":[{"local":"<PLAIN_ANALOG_HOME_POSIX>/pdks"}]}
   {"include":"library.source.jsonl","sources":[{"local":"toa-lib"}]}
   ```
   Open the **project root** in TOA Viewer (0.1.3+) so it scans both `toa-lib/**` and the external PDK library list simultaneously and launches **Open Laylark** with zero mount dialogs. You can also append machine-local `file` lines via `toa source -dr toa-lib/tpl_<40-hex> -o workspace.source.jsonl` (honored **only** in untracked workspace lists outside library directories). For Spectre or mixed-dialect SPICE/Spectre testbenches, `run_flow.py sim` passes `--lang-switch` to `toa tpl assemble` automatically (or on explicit `--lang-switch`).
3. **Concrete Open-PDK TOA Binding (Default) vs Portable Mode B (`uses: {pdk: external}`)**:
   - **Open-source PDKs (`mock*`, `sky130A`, `gf180mcuD`, `ihp_sg13g2`)**: Default to concrete TOA binding in `lay.yaml` (`uses: {pdk: lay_<pdk_hash>}` and `techmap` entries with `source: {object: lay_<pdk_hash>, path: ...}`, keeping `load("@pdk/tech.lyk", "Tech")` unchanged in `src/main.lyk`) plus `lay_<pdk_hash>` in `toa.yaml -> dependencies.toa`. `scripts/run_flow.py layout` resolves `lay_<pdk_hash>` through `-w <workspace.source.jsonl>` without adding redundant `--mount pdk=...`, and still injects `"maturity": "placeholder"` on the mounted `@pdk` root when `pdk.maturity == "placeholder"`.
   - **Commercial NDA PDKs or cross-process portable templates**: Keep TOA Mode B `uses: {pdk: external}` (or bind a private intranet `lay_<hash>` internally and sanitize drafts with `toa lay sanitize` before sharing, always reviewing `toa source LIBDIR --publish --to ADDRESS -n` first). For `uses: {pdk: external}`, `run_flow.py layout` resolves the `@pdk` root from `pdk.json` `capabilities.layout.laylark_root` first (falling back to `backend/laylark/tech` and `backend/laylark`) and passes `--mount pdk=<root>` automatically.
4. **Swapping Execution Backends**: Edit `execution.layout`, `execution.simulator`, `execution.drc`, `execution.lvs`, and `execution.pex` in `project.yaml` to select `local` / `ngspice` / `pa-verify` / `seancer` / `custom` (legacy `klayout`, `magic`, and `netgen` remain accepted for compatibility). Canonical `seancer` job kinds include open-EDA remote kinds (`layout.laylark-build@1`, `sim.ngspice@1`, `layout.pa-verify-drc@1`, `layout.pa-verify-lvs@1`, `layout.pa-verify-pex@1`) as well as commercial-EDA kinds (`sim.spectre@1`, `layout.calibre-drc@1`, `layout.calibre-lvs@1`, `layout.calibre-pex@1`). `run_flow.py` automatically tailors `--set` parameters per kind—passing `pdk`/`variant`/`corner`/`temp`/`threads`/`entry`/`vars`/`raw_mode`/`filetype` to `sim.ngspice@1` without Spectre-only flags, omitting Calibre-only `rule`/`device_map`/`extract` flags on `layout.pa-verify-{drc,lvs,pex}@1`, and mapping `--pex-mode` / `--pex-no-coupling` to `mode=c|rc` and `coupling=true|false` (with optional `schematic`) on `layout.pa-verify-pex@1`. For `layout.calibre-pex@1` (Seancer `server/v0.3.8+`), pass `--pex-ground <NET|0>` / `--pex-ground-export none|global` (or `execution.pex.{ground,ground_export}` in `project.yaml`) to configure the extracted reference ground, and inspect `summary.reference_net` (propagated into `verify-summary.json` with non-blocking warnings if `binding == "floating_internal"` or `warnings` is non-empty). By default, `run_flow.py` emits a safe handoff JSON (`status: "handoff"`, exit `2`); add `--submit` (and optional `--wait 5m`) to invoke `seancer run <kind>` directly. Keep remote cluster credentials and endpoints exclusively in untracked user-level config files outside this repository.
5. **L1 Zero-Download PDK & `server_only` Ref Chaining (`seancer` client >= 0.4.2 / server >= 0.3.3)**: When working against a protected foundry PDK without downloading proprietary models, GDS, or decks locally, mount a lightweight client stub pack (`pack_kind: "stub"`) locally and chain server-only outputs directly between Seancer jobs:
   ```sh
   # 1. Remote Laylark build -> server_only layout_ref + downloadable build-summary.json & preview.png
   python scripts/run_flow.py layout --backend seancer --lay lay_<40-hex> --ckt ckt_<40-hex> --render --submit --run-id lay-01
   # 2. Remote Calibre DRC/LVS/PEX consuming layout_ref from --lay-run (no local GDS; server applies device_map.json)
   python scripts/run_flow.py verify --kind all --lay-run runs/lay-01 --ckt ckt_<40-hex> --top <cell> --submit --run-id ver-01
   # 3. Remote post-layout Spectre simulation consuming server_only pex_ref from --pex-run
   python scripts/run_flow.py sim --tpl tpl_<40-hex> --pex-run runs/ver-01 --pex-top <subckt> --pex-include auto --submit --run-id post-01
   ```
   Under stub mode, `run_flow.py layout` always runs local `laylark check` with `"maturity": "placeholder"` (never passing local `--production`), reserving `production=true` for remote `layout.laylark-build@1`. For `run_flow.py sim`, prefer `models: []` in `tpl.yaml` for clean `toa evd new`; if legacy `tpl.yaml` entries declare model files missing from the stub pack, `run_flow.py` supplies temporary zero-byte scratch placeholders during local `toa tpl assemble` and strips them before Seancer submission. Pass `--no-server-device-map` on `verify` to disable server-side `device_map.json` translation (`--set device_map=false`).
