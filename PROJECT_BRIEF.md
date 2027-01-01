# Project Brief

> Complete this brief during **G0** before writing transistor netlists or layout generators. Keep all architectural assumptions and specification trade-offs logged here so every persistent track shares the same source of truth.

## 1. Objective & Scope

- **Project Name:** `<project-name>`
- **Primary Block / System:** `<e.g., 5-transistor differential OTA, bandgap reference, SAR ADC>`
- **Target PDK:** `<mock180 | mock130 | mock90 | mock65 | mock40 | mock28 | sky130A | gf180mcuD | ihp_sg13g2 | external-pdk-id>`
- **Target Signoff Gate:** `<G2 Pre-Sim | G4 DRC/LVS | G5 Post-Sim PEX>`

## 2. Target Specifications

Normative numeric targets live in [specs/targets.yaml](specs/targets.yaml). Summarize the critical trade-offs and operating conditions here:

| Parameter | Target | Condition | Priority |
| --- | --- | --- | --- |
| Supply Voltage (`vdd`) | `1.8 V +/- 10%` | `tt / ss / ff`, `-40..125 C` | Must |
| DC Open-Loop Gain | `>= 30 dB` | `CL = 1 pF` | Must |
| Unity-Gain Bandwidth | `>= 20 MHz` | `CL = 1 pF` | Must |
| Phase Margin | `>= 60 deg` | `CL = 1 pF` | Must |
| Quiescent Current | `<= 100 uA` | Nominal `tt`, `27 C` | Target |

## 3. Architecture Partitioning

List each sub-block that will receive a frozen TOA `ifc` object at **G1**:

| Block (`ifc.module`) | Ports | Role | Persistent Track Owner |
| --- | --- | --- | --- |
| `top-block` | `inp, inn, out, vbias, vdd, vss` | Top-level analog core | `frontend` / `backend` |

## 4. Verification & Signoff Strategy

- **Pre-Layout Sim (`G2`–`G3`):** Nominal smoke test first (`tt`, `27 C`), then corner sweep (`tt`, `ss`, `ff` across temperature/supply), then Monte Carlo (`kind: mc`) where mismatch models are supported.
- **Physical Verification (`G4`):** Laylark 0.2 (`.lyk`) layout generation verified with `--check --check-level full --fail-on violation,unchecked` and offline `laylark assert`, followed by DRC and LVS signoff via `pa-verify` (covers `mock180`–`mock28` and zero-Magic `sky130A`/`gf180mcuD`/`ihp_sg13g2` via headless `strmrun`) or a configured Calibre/remote runner.
- **Post-Layout Sim (`G5`):** 2.5D RC parasitic extraction via `pa-verify pex` (`verification/pex/stack.json`, or `scripts/run_flow.py verify --kind pex|all`) or remote `seancer` (`layout.calibre-pex@1`), simulated on critical corners and diffed against pre-sim using `toa evd compare`.

## 5. Assumption & Decision Log

| Date | Gate | Decision / Assumption | Rationale | Approved By |
| --- | --- | --- | --- | --- |
| `YYYY-MM-DD` | `G0` | Initial brief created from PlainAnalog template | Baseline setup | Human Owner |
