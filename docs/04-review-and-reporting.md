# 04 — Red-Team Audit, Triage, and Evidence-Backed Reporting

Use this document when running an isolated one-shot **Red-Team Audit**, triaging findings as the **Project Coordinator**, or writing final gate signoff reports under `reports/`.

## 1. Independent Red-Team Audit Checklist

Run audits in a fresh read-only subagent with zero editing privileges. Check every applicable item for the target gate and cite exact file paths, line numbers, and command outputs.

### A. TOA Integrity & Hygiene (`G1+`)
- [ ] `.gitattributes` at repository root contains `* -text` (LF-only).
- [ ] `toa --offline --no-workspace verify --types --json <lib>` exits `0` with `0` errors.
- [ ] Zero sealed `<prefix>_<40-hex>` directories edited in place; zero dotfiles inside TOA objects.
- [ ] Strict TOA YAML subset honored (LF-only, `1.0e-9` float format, quoted digit-leading strings).
- [ ] Full `<prefix>_<40-hex>` names used in all manifests and type files.

### B. Circuit Physics & Anti-Cheating (`G2+`)
- [ ] Zero ideal sources, controlled sources, ideal passives, or behavioral macros inside DUT (`form: transistor`).
- [ ] Every device `(w, l, nf, m)` stays within PDK characterization limits and matches the verified `W/L/nf` convention (`docs/01-pdk-and-devices.md`).
- [ ] DC operating points confirm intended operating regions (saturation/subthreshold headroom across corners, no rail-clamped outputs).
- [ ] Testbench loads, stimuli, and tolerances match `PROJECT_BRIEF.md` and `specs/targets.yaml` with no unapproved loosening.

### C. RNL Schematic Clarity (`G2+`)
- [ ] `rnl check` reports `0` errors, `0` violations, and `0` warnings on every block netlist.
- [ ] Key analog structures (`$DIFFERENTIAL_PAIR_N/_P`, `$CURRENT_MIRROR_N/_P`, `$BRANCH`, etc.) are explicitly declared via `@AS` without `priority="disabled"`.
- [ ] Supply/ground nets are registered in `$SUPPLY_NET_SET` / `$GROUND_NET_SET`.

### D. Laylark Layout & Physical Verification (`G4+`)
- [ ] Layouts are authored in Laylark 0.2 (`.lyk`) and sealed as `lay` objects.
- [ ] `laylark build --config eval-config.json --out-dir out --check --check-level full --fail-on violation,unchecked --json` and offline `laylark assert` pass with `completed: true`, `0` violations, `0` unchecked, and `0` skipped subcell assertions.
- [ ] Every `waiver(...)` has a clear reason, narrow `region`/`path`, and bounded `max_hits`, with zero unused or overflow waivers.
- [ ] Physical DRC and LVS signoff reports (`pa-verify` or configured remote Calibre runner) exist and show `0` errors/mismatches against the assembled `ckt` netlist.
- [ ] For **G5**, post-layout RC extraction (`pa-verify pex` or remote `layout.calibre-pex@1`) completed cleanly and pre- vs post-sim deltas were audited with `toa --json evd compare`.

### E. Evidence Reproducibility & Public/NDA Safety (`G2+`, `G5`)
- [ ] Every reported metric traces to a sealed `evd_<40-hex>` with relative `environment.simulator.command`.
- [ ] Monte Carlo records (`kind: mc`) passed `toa evd check --fix` against `evidence/samples.csv`.
- [ ] Zero proprietary PDK files, private hostnames, credentials, absolute local paths, `workspace.source.jsonl`, `toa-run.json`, or `eval-config.json` tracked in Git.
- [ ] `toa --json source <lib> --publish --to <addr> --base <dir> -n` disclosure list reviewed by human before release.

---

## 2. Coordinator Triage Template

After receiving an audit report, the Coordinator triages every finding (per the **Coordinator Review-Finding Interception Principle** in `docs/02-multi-session-workflow.md`) and logs it in `STATE.yaml` (`triage_log`) and the gate report:

| Finding ID | Source | Claimed Severity | Active Gate Relevance | Disposition | Action / Technical Rationale |
| --- | --- | --- | --- | --- | --- |
| `AUD-01` | Red-Team Audit | P0 | G2 (Blocking) | **Accept** | Routed to `frontend` track: replace ideal bias resistor inside DUT with PDK device. |
| `AUD-02` | Red-Team Audit | P1 | G4 (Future) | **Defer** | Logged in `STATE.yaml` `open_risks` for G4 layout guard-ring review. |
| `AUD-03` | Red-Team Audit | P2 | Out of Scope | **Reject** | Over-defensive: adding runtime retry wrappers to offline local script adds complexity with no realistic failure mode. |

Corresponding `STATE.yaml` entry shape:

```yaml
triage_log:
  - id: AUD-01
    gate: G2
    disposition: accept
    owner: frontend
    summary: Replace ideal resistor inside DUT with PDK resistor
    status: closed
```

---

## 3. Evidence-Backed Spec Comparison Report Template

Save completed reports under `reports/<gate>-<block>-signoff.md`:

```markdown
# <Block / Project> — Gate <G2|G3|G4|G5> Signoff Report

- **Date:** YYYY-MM-DD
- **PDK:** `<pdk-id>`
- **Interface (`ifc`):** `ifc_<40-hex>`
- **Circuit (`ckt`):** `ckt_<40-hex>`
- **Layout (`lay`):** `lay_<40-hex>` (G4+)
- **Test Plan (`tpl`):** `tpl_<40-hex>`

## Specification Comparison

| Metric | Target (`specs/targets.yaml`) | Pre-Sim Nominal (`tt`, 27 C) | Pre-Sim Worst Corner | Post-Sim PEX Worst Corner | Margin | Evidence (`evd`) |
| --- | --- | --- | --- | --- | --- | --- |
| `dc_gain_db` | `>= 30.0 dB` | `<value>` | `<value> (<corner>)` | `<value> (<corner>)` | `<margin>` | `evd_<40-hex>` |
| `ugbw_hz` | `>= 20.0 MHz` | `<value>` | `<value> (<corner>)` | `<value> (<corner>)` | `<margin>` | `evd_<40-hex>` |
| `phase_margin_deg` | `>= 60.0 deg` | `<value>` | `<value> (<corner>)` | `<value> (<corner>)` | `<margin>` | `evd_<40-hex>` |
| `idd_a` | `<= 100 uA` | `<value>` | `<value> (<corner>)` | `<value> (<corner>)` | `<margin>` | `evd_<40-hex>` |

## Verification Summary

- **TOA Verify:** `toa --offline --no-workspace verify --types --json` -> `ok: true`, `errors: 0`
- **RNL Check:** `rnl check` -> `0 errors, 0 violations, 0 warnings`
- **Laylark Full Check & Offline Assert (G4+):** `satisfied: <N>, violation: 0, unchecked: 0, waived: <W>, skipped_subcell_assertions: 0`
- **Physical DRC / LVS (`G4+`):** `<PASS / pa-verify or remote runner & deck identifier>`
- **Post-Layout PEX (`G5`):** `<pa-verify pex mode=rc or remote PEX summary: C_total, caps, resistors>`
- **Pre vs Post Regression (`toa evd compare`, G5):** `<summary>`

## Waivers, Triage Summary, and Open Risks

- List every Laylark `waiver(...)` with reason, region/path, and hit count.
- Link accepted/deferred/rejected audit findings from `STATE.yaml`.
```
