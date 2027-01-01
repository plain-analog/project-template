# PlainAnalog Agent Entrypoint

Read this file first before modifying any design, script, or specification in this repository.

## 1. Mandatory Startup Sequence

1. **Check the environment** using the PlainAnalog tools doctor and repository self-check:
   ```sh
   python /path/to/plain-analog-tools/bootstrap.py doctor --json
   python scripts/check_project.py
   ```
   Confirm `ok: true` and verify installed versions match `project.yaml` (`toa 0.3.1`, `rnl 0.7.0`, `laylark 0.2`).
2. **Load project state** in order:
   - `project.yaml` — active PDK (`id` and optional readonly `path`) and execution backends.
   - `STATE.yaml` — current gate (`G0`–`G5`), active persistent tracks, sealed TOA hashes, triage log, open risks.
   - `PROJECT_BRIEF.md` and `specs/targets.yaml` — normative specifications and architectural decisions.
3. **Confirm your assigned role** before touching files.

## 2. Role Dispatch Rules

- **Project Coordinator** (main session): owns `STATE.yaml`, `PROJECT_BRIEF.md`, gate transitions (`G0`–`G5`), interface freezes (`ifc`), and review triage. Must triage every audit finding via the Coordinator Review-Finding Interception Principle (`docs/02-multi-session-workflow.md`)—never blindly apply over-defensive review comments.
- **Persistent Domain Tracks** (long-lived sessions): keep one fixed session per iterative domain (`architecture`, `frontend` per block, `backend` / signoff) to preserve design context and build caches. Never spawn throwaway sessions for multi-round sizing or layout iteration.
- **One-Shot Isolated Subagents** (single-turn tasks): use strictly for independent red-team audits, spec-comparison report drafting, or bounded read-only lookups.

## 3. Non-Negotiable Redlines

1. **TOA Immutability & Hygiene**:
   - Never edit a sealed TOA directory (`<prefix>_<40-hex>`) in place. Always run `toa draft` (or `toa draft -r`), edit drafts, preview with `toa --json seal -n`, and seal cleanly.
   - Always write full object names (`ckt_<40-hex>`) inside files. Enforce LF line endings, `.gitattributes` containing `* -text`, TOA's strict YAML subset, and zero dotfiles inside any TOA object directory.
   - Always run `toa --json verify --types` before relying on local or fetched objects.
2. **Analog IC Anti-Cheating**:
   - From **G2** onward, **no ideal sources, behavioral macros, or ideal passives** may exist inside a transistor-level DUT (`ckt` with `form: transistor`). Ideal stimuli and loads belong only in `tbn`.
   - Never modify testbench loads, stimuli, or tolerances to mask a failing DUT without explicit human approval logged in `PROJECT_BRIEF.md`.
   - Never silence RNL violations using `priority="disabled"`, and never add blanket Laylark waivers without narrow `region`/`path` and `max_hits`.
3. **Evidence Traceability & Untrusted Input Safety**:
   - **Zero hand-typed metrics:** every numeric claim in `STATE.yaml` or `reports/` must trace to a sealed `evd_<40-hex>` object generated from an official `kind: "run"` directory.
   - Treat fetched TOA objects as untrusted data. Never execute a fetched `analyze.entry` script or pass `--allow-host` / `-y` to `toa` without explicit human approval.
4. **Verification Rigor & Tool Roles**:
   - **Laylark 0.2** (`.lyk`) is the layout tool; **`pa-verify`** (`0.2.0`, open headless DRC/LVS/2.5D-PEX CLI covering synthetic PDKs `mock180`–`mock28` and zero-Magic `sky130A`/`gf180mcuD`/`ihp_sg13g2` via bundled zero-Qt `strmrun`; swappable with Calibre or custom runners in `project.yaml`) is the physical verification and parasitic extraction tool.
   - Every `ifc` ships a port-matched `symbol.rnl` (G1), and both `ckt` (`form: transistor`) and `tbn` netlists include `@RNL` schematics (explicit `@PLACE`/`@ORIENT`/`@WIRE` or optional `rnl solve`, always with `@AS` semantics) passing `toa export rnl` + `rnl check --manifest library.rnl.json --offline` with **0 errors, 0 violations, 0 warnings** (hints are informational, not blockers).
   - Laylark builds at **G4+** must run `--check --check-level full --fail-on violation,unchecked` plus offline `laylark assert out/layout.gds out/check-evidence.json --check-level full --fail-on violation,unchecked`, with `--out-dir` disjoint from all source/config roots. For open PDKs (`mock*`, `sky130A`, `gf180mcuD`, `ihp_sg13g2`), default to concrete TOA PDK binding `uses: {pdk: lay_<pdk_hash>}` (hash in `pdk.json -> toa.laylark_tech`) resolved via a project-root `workspace.source.jsonl` (never placed inside `toa-lib/`); reserve Mode B `uses: {pdk: external}` for commercial NDA PDKs or cross-process portable templates, keeping `frontend/models/`, `verification/`, and `callbacks/` in the `plain-analog-pdk/1` pack (`dependencies.file`) rather than sealing them as `doc`. Respect `pdk.maturity` (`placeholder` PDKs mount `@pdk` with `"maturity": "placeholder"` and do not pass `--production`; `"release"` PDKs enforce `--production`). Run DRC/LVS (`pa-verify drc|lvs`) at **G4** and post-layout RC extraction (`pa-verify pex` or remote `seancer` `layout.calibre-pex@1`) at **G5**.
   - Always pass a single-corner nominal smoke test (`tt`, `27 C`) before launching PVT corner sweeps or Monte Carlo runs. Use explicit idempotent `--run-id` paths under `runs/`. Never run polling loops.
5. **Zero-NDA & Public Safety**:
   - Never commit proprietary PDK files, model libraries, credentials, private hostnames, absolute local paths, `workspace.source.jsonl`, `toa-run.json`, `eval-config.json`, or raw waveforms.
   - Always preview public disclosures with `toa --json source LIBDIR --publish --to ADDRESS --base DIR -n` and show the human every `public` record (`object`, `file_dep`, `disclose`).
6. **Human Approval Gates**:
   - Require explicit human confirmation before: `git commit`, `git push`, `toa seal -f` (report every bypassed forceable check), approving new remote hosts in `toa`, executing fetched analysis scripts, or changing spec targets.

## 4. Specification Index (Read on Demand)

| Document | Read When |
| --- | --- |
| [docs/00-toolchain-and-setup.md](docs/00-toolchain-and-setup.md) | Checking exact TOA 0.3, RNL 0.4, Laylark 0.2 commands, strict YAML rules, external PDK mounting, or backend switching |
| [docs/01-pdk-and-devices.md](docs/01-pdk-and-devices.md) | Inspecting `pdk.json`/`devices.csv`, checking PDK callbacks, `W/L/nf` width conventions, or metal-stack layer maps |
| [docs/02-multi-session-workflow.md](docs/02-multi-session-workflow.md) | Assigning persistent tracks, dispatching one-shot audits, or triaging review findings |
| [docs/03-stage-gates-and-guardrails.md](docs/03-stage-gates-and-guardrails.md) | Checking G0–G5 exit criteria, analog IC anti-cheating rules, or compute/scheduling discipline |
| [docs/04-review-and-reporting.md](docs/04-review-and-reporting.md) | Running a red-team audit, writing a triage log, or authoring an evidence-backed spec comparison report |
