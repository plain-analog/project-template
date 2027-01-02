# PlainAnalog Project Template

A plain-text, AI-native analog and mixed-signal (AMS) IC project template built around independent open formats ([**TOA 0.3**](https://true-openaccess.github.io/toa/), [**RNL 0.4**](https://rich-netlist.github.io/rnl/), [**Laylark 0.2**](https://layout-lark.github.io/laylark/)) and swappable open or remote execution engines (`ngspice`, `pa-verify`, [**Seancer**](https://many-question.github.io/seancer/), or custom runners). Laylark 0.2 (`.lyk`) handles layout authoring and GDSII generation, while `pa-verify` (`0.2.0`, powered by headless `klayout.db` and zero-Qt `strmrun` Ruby decks; swappable with Calibre or custom runners) handles headless DRC, LVS, and 2.5D RC PEX.

> **Adopt at Any Layer:** PlainAnalog is a composable workflow proposal, not a monolithic EDA lock-in. Click **Use this template** to adopt the complete `G0`–`G5` workflow, or copy only the pieces you need—just `AGENTS.md` + `docs/`, just the TOA library structure, just RNL schematics, or just Laylark layout generators.

## Repository Layout

```text
.
├── .gitattributes              # Mandatory `* -text` for deterministic TOA hashing
├── .gitignore                  # Excludes runs/, local handoffs, waveforms, secrets
├── AGENTS.md                   # Concise (<150 lines) AI agent entrypoint & redlines
├── PROJECT_BRIEF.md            # Target specs, architecture, and decision log
├── project.yaml                # Project metadata, PDK binding, execution backends
├── STATE.yaml                  # Machine-readable G0–G5 gate & track state
├── docs/
│   ├── 00-toolchain-and-setup.md
│   ├── 01-pdk-and-devices.md
│   ├── 02-multi-session-workflow.md
│   ├── 03-stage-gates-and-guardrails.md
│   └── 04-review-and-reporting.md
├── specs/targets.yaml          # Structured target specification table
├── models/                     # Behavioral models & system budgets (G1)
├── toa-lib/                    # Project TOA 0.3 design objects (ifc/ckt/tbn/tpl/lay/evd)
├── reports/                    # Evidence-backed spec comparison & audit reports
├── scripts/
│   ├── check_project.py        # Self-check for repo hygiene, schemas, TOA, and RNL
│   ├── run_flow.py             # Thin execution runner reading project.yaml
│   └── test_project_scripts.py # Stdlib unit tests for check_project.py & run_flow.py
└── examples/ota-5t-mock/       # Complete 5-transistor OTA reference example (mock180)
```

## Quick Start

1. **Install the PlainAnalog toolchain** using [`plain-analog/tools`](https://github.com/plain-analog/tools) (modular toolboxes `plain-core`, `open-sim`, `open-pv`, `remote-eda`, `viewers`; defaults to `--profile core`, with `--profile minimal` kept as a compatibility alias, installing `plain-core`, `ngspice`, `pa-verify`, `seancer`, and `mock180` automatically with zero overrides):
   ```sh
   ./install.sh                                                  # Linux/macOS (Windows: .\install.ps1)
   # Or invoke bootstrap.py directly:
   python /path/to/plain-analog-tools/bootstrap.py list-toolboxes
   python /path/to/plain-analog-tools/bootstrap.py install --profile core
   python /path/to/plain-analog-tools/bootstrap.py doctor --json
   ```
   - **Lightweight remote-cluster install** (no local open engines or open PDKs): `bootstrap.py install --toolbox plain-core,remote-eda --pdk none`.
   - **Full desktop install or incremental expansion**: pass `--profile full` (adds desktop `viewers`—including TOA Viewer `viewer-v0.1.4`, RNL Viewer `0.7.3`, and Laylark Viewer—plus `sky130A`, `gf180mcuD`, and `ihp_sg13g2` with built-in cross-platform `ngspice` OSDI plugins `psp103`, `psp103_nqs`, `r3_cmc`, `mosvar` via `NGSPICE_OSDI_DIR`), or add viewers later via `bootstrap.py upgrade --toolbox viewers`.
   - **Check for updates & upgrade**: online installations can run `python /path/to/plain-analog-tools/bootstrap.py check-updates [--json]` and `python /path/to/plain-analog-tools/bootstrap.py upgrade --latest` (air-gapped/offline users continue updating with newer `-core`/`-full` offline bundles).
   - **Release bundle tiers**: choose `lite` (lightweight online bootstrapper), `-core` (headless offline bundle with all 9 open PDKs and zero desktop viewers), or `-full` (complete offline desktop bundle including all three viewers).
2. **Verify this repository**:
   ```sh
   python scripts/check_project.py
   ```
3. **Inspect the self-contained reference 5T-OTA example (`examples/ota-5t-mock/`)** (bundles `mock180`'s sealed `lay_d9a871c2c6b700746f41b89b8e07bf884bcaf3aa` and `library.source.jsonl`, so opening `examples/ota-5t-mock/` directly in TOA Viewer renders the layout via **Open Laylark** with zero mount dialogs):
   ```sh
   toa --offline --no-workspace verify --types --rnl-path "$PLAIN_ANALOG_HOME/pdks/mock180/frontend/symbols" --json examples/ota-5t-mock
   rnl check --manifest examples/ota-5t-mock/library.rnl.json --entry ckt_eed5b14121559a5059219a5aeacc9a4e2024c7f1/ota_5t.sp --offline
   rnl check --manifest examples/ota-5t-mock/library.rnl.json --entry tbn_54ae9d7d3a2327389146f0d499c24f7d6889d2e4/tb_ac.sp --offline
   python scripts/check_project.py --prefix "$PLAIN_ANALOG_HOME" --strict-rnl
   ```
4. **Customize for your project**:
   - Edit `project.yaml`, `PROJECT_BRIEF.md`, and `specs/targets.yaml`.
   - Start at gate `G0` in `STATE.yaml` and point your AI coding agent at `AGENTS.md`.
   - When adding your first TOA object under `toa-lib/`, remove `toa-lib/.gitkeep`. Never place dotfiles inside any TOA object directory.
   - `scripts/run_flow.py sim` writes `toa-run.json` under `runs/<run_id>/assemble`; when creating evidence from the repository root, pass `-w toa-lib` (for example, `toa evd new runs/<run_id>/assemble -w toa-lib -o toa-lib`) to avoid `W_EVD_TEST`.

## Mounting an External PDK or Remote Backend

By default, `project.yaml` targets the clean-room MIT **`mock180`** reference PDK (part of the 9-PDK lineup in `plain-analog/pdks v0.6.2`: 6 synthetic MIT OpenPDK BSIM4.8.1 packs `mock180`–`mock28` with 5 corners `tt/ss/ff/sf/fs`, native Spectre decks including `mc`, shared-diffusion multi-finger MOS support via the `mf` suite and `spice_nf_um` callback, and 82 native OpenSTD `BWP12T` standard cells with 3-corner Liberty + 21 portable aliases, plus 3 zero-Magic Apache-2.0 open foundry packs `sky130A`, `gf180mcuD`, and `ihp_sg13g2` 130 nm SiGe BiCMOS with 21 core mixed-signal `stdcells/`; all 9 ship native TOA `lay` packaging, standardized RNL 0.4 device and power-pinned logic symbols where standard 4-terminal MOS devices auto-select 3-terminal symbols when bulk ties to supply/ground and stay 4-terminal for independent/reverse bias—legacy schematics manually wiring `B` can use explicit `@SET-SYMBOL` per `docs/RNL_SYMBOLS.md`—and `verification/pex/stack.json`) with local `ngspice` simulation (including built-in OSDI plugins across all 5 platforms) and `pa-verify` headless DRC/LVS/PEX (`python scripts/run_flow.py verify --kind all`). To switch to a local read-only foundry or open-source PDK and/or a remote execution cluster:

1. Set `pdk.id` in `project.yaml` and place your read-only external PDK pack out-of-tree at `$PLAIN_ANALOG_PRIVATE_PDK_HOME/<pdk.id>` or `~/.plain-analog-private/pdks/<pdk.id>` (cross-host resolution precedence: `--pdk` > `$PLAIN_ANALOG_PRIVATE_PDK_HOME/<id>` > `~/.plain-analog-private/pdks/<id>` > `project.yaml -> pdk.path` > `<prefix>/pdks/<id>`). This lets Linux servers and Windows/macOS workstations share the exact same `project.yaml` without host-specific paths.
2. For open-source PDKs (`mock*`, `sky130A`, `gf180mcuD`, `ihp_sg13g2`), bind `lay.yaml` concretely with `uses: {pdk: lay_<pdk_hash>}` (look up the hash in `pdk.json -> toa.laylark_tech`) and place an untracked `workspace.source.jsonl` at the **project root** (never inside `toa-lib/`) including `<PLAIN_ANALOG_HOME>/pdks/library.source.jsonl` and `toa-lib/library.source.jsonl`; open the **project root** in TOA Viewer for one-click **Open Laylark** with zero dialogs. Reserve Mode B `uses: {pdk: external}` for commercial NDA PDKs or cross-process portable templates, and keep `frontend/models/`, `verification/`, and `callbacks/` in the `plain-analog-pdk/1` pack (`dependencies.file`) without sealing them as `doc`.
3. Switch `execution.simulator`, `execution.drc`, `execution.lvs`, or `execution.pex` to `seancer` or `custom`.
4. Never commit external PDK files, private server addresses, credentials, `workspace.source.jsonl`, `toa-run.json`, or `eval-config.json` into Git. See [docs/00-toolchain-and-setup.md](docs/00-toolchain-and-setup.md) and [docs/01-pdk-and-devices.md](docs/01-pdk-and-devices.md).

## Upgrading Toolchain & Syncing Template Scripts

- **Toolchain version compatibility**: `project.yaml -> toolchain` (`toa`, `rnl`, `laylark`) records your project's tested baseline and is informational—`scripts/check_project.py` does not fail on compatible minor/patch tool upgrades (for example `toa 0.3.1` -> `0.3.2`). Update those fields only when intentionally adopting a new baseline.
- **Syncing scripts into an existing project**: When upgrading an older project to a newer `project-template` revision, copy only the self-contained `scripts/check_project.py` and `scripts/run_flow.py` (optionally `scripts/test_project_scripts.py`), leaving your `project.yaml`, `AGENTS.md`, `toa-lib/`, and `docs/` intact. Add any new optional `project.yaml` keys only if you need those features, then verify with:
  ```sh
  python -B scripts/check_project.py --json
  ```

## License

- Code, scripts, configuration templates, and the `examples/ota-5t-mock/` reference design are licensed under the [MIT License](LICENSE).
- Documentation files (`README.md`, `AGENTS.md`, `PROJECT_BRIEF.md`, and `docs/*.md`) are licensed under [CC-BY-4.0](https://creativecommons.org/licenses/by/4.0/).
