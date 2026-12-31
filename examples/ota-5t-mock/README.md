# Reference Example: 5-Transistor Differential OTA (`ota-5t-mock`)

A complete, self-contained, cryptographically sealed **TOA 0.3** reference library demonstrating the full PlainAnalog open-source analog IC flow on a 5-transistor CMOS operational transconductance amplifier (`ota_5t`) targeting the clean-room MIT **`mock180`** reference PDK (`1P4M`, `dbu = 1 * nm`, `grid = 5 * nm`, `vdd = 1.8 V`, `maturity: placeholder`). Because this example bundles the sealed `mock180` technology object (`lay_d9a871c2c6b700746f41b89b8e07bf884bcaf3aa`) and `library.source.jsonl`, opening `examples/ota-5t-mock/` directly in TOA Viewer resolves `@pdk` and renders the layout via **Open Laylark** with zero mount dialogs. In TOA Viewer, click **Open RNL** on **`tpl_1952bb5aed6aa41bb082e4be64954ba383cfc968`** to drill directly from `X0` in `tb_ac.sp` into the `ota_5t.sp` schematic (opening `tbn` alone displays `X0` only as its `ifc/symbol.rnl` symbol).

## Sealed TOA 0.3 Objects

| Object Name | Type | Purpose |
| --- | --- | --- |
| `ifc_21cf1240c1bc6dc6a1df32c5a24e9cab84c349b6` | `ifc` | Frozen module contract (`ota-5t`) with 6 ports (`inp`, `inn`, `out`, `vbias`, `vdd`, `vss`) and port-matched `symbol.rnl` |
| `ckt_91e786c2c219a94c85650ac70f0899eeba6e737c` | `ckt` | Transistor-level SPICE netlist (`nch` / `pch`, total-width `w`, single-finger LVS-compatible) with explicit-coordinate RNL 0.4 schematic + `@AS` semantics (`0` errors / violations / warnings / hints) |
| `tbn_54ae9d7d3a2327389146f0d499c24f7d6889d2e4` | `tbn` | AC open-loop + DC OP testbench (`ngspice` `nutascii`, matched `ibias = 40 uA` replica bias) with explicit-coordinate RNL 0.4 schematic instantiating `ifc/symbol.rnl` + dialect-tolerant `ngspice`/`Spectre` Python stdlib analyzer |
| `tpl_1952bb5aed6aa41bb082e4be64954ba383cfc968` | `tpl` | Test plan covering `tt`/`ss`/`ff` at `27 C` plus `ss`/`ff` at `-40 C` and `125 C` (`models.lib`) |
| `lay_d9a871c2c6b700746f41b89b8e07bf884bcaf3aa` | `lay` | Sealed `mock180` Laylark 0.2 technology & device library (`Devices` -> `BaseTech`, `Tech` -> `Devices`, plus `viewer.styles.json`) |
| `lay_08e772c6fc086425c2ac0e9867dbf0ba0066c8cb` | `lay` | Symmetric two-row Laylark 0.2 layout generator bound concretely via `uses: {pdk: lay_d9a871c2c6b700746f41b89b8e07bf884bcaf3aa}` (`src/main.lyk` unchanged with `load("@pdk/tech.lyk", "Tech")`), `49` full assertions |
| `evd_7fd040c2660d0fb30a24b6fedc86c71f0da166d6` | `evd` | Sealed `ngspice 47` evidence (`ac_op/tt/nom`) + Laylark/DRC/LVS physical signoff summary |
| `evd_910d15148d32975bbeed90b7673fc0638b588f33` | `evd` | Sealed `ngspice 47` evidence (`ac_op/ss/nom`) |
| `evd_c860acd475bdc92701d2b31450651d2e911c6ffe` | `evd` | Sealed `ngspice 47` evidence (`ac_op/ff/nom`) |

## Verified Results (`ngspice 47` + `laylark 0.2` + `pa-verify`)

### Simulation Corners (`vdd = 1.8 V`, `vcm = 0.9 V`, `ibias = 40 uA`, `cload = 1 pF`)

| Corner | Temp | DC Gain (`>= 30 dB`) | UGBW (`>= 20 MHz`) | Phase Margin (`>= 60 deg`) | `Idd` (`<= 100 uA`) | `Vout_dc` (`0.4..1.4 V`) | Sealed Evidence |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `tt` | `27 C` | **43.70 dB** | **48.07 MHz** | **82.40 deg** | **38.83 uA** | **0.9014 V** | `evd_7fd040c2660d0fb30a24b6fedc86c71f0da166d6` |
| `ss` | `27 C` | **43.73 dB** | **42.82 MHz** | **81.87 deg** | **37.16 uA** | **0.9010 V** | `evd_910d15148d32975bbeed90b7673fc0638b588f33` |
| `ff` | `27 C` | **43.58 dB** | **52.04 MHz** | **82.71 deg** | **39.39 uA** | **0.9019 V** | `evd_c860acd475bdc92701d2b31450651d2e911c6ffe` |
| `ss/cold` | `-40 C` | **43.70 dB** | **52.13 MHz** | **82.41 deg** | **38.32 uA** | **0.9012 V** | PVT check (`tpl_1952bb...`) |
| `ss/hot` | `125 C` | **43.66 dB** | **32.42 MHz** | **81.29 deg** | **33.65 uA** | **0.9007 V** | PVT check (`tpl_1952bb...`) |
| `ff/cold` | `-40 C` | **43.54 dB** | **62.09 MHz** | **82.96 deg** | **39.47 uA** | **0.9021 V** | PVT check (`tpl_1952bb...`) |
| `ff/hot` | `125 C` | **43.36 dB** | **41.55 MHz** | **82.51 deg** | **39.08 uA** | **0.9017 V** | PVT check (`tpl_1952bb...`) |

### Physical & Schematic Verification

- **RNL 0.4 (`library.rnl.json` Format 3 manifest)**: `0` errors, `0` violations, `0` warnings, `0` hints across both `ota_5t.sp` (`ckt`) and `tb_ac.sp` (`tbn` instantiating `ifc/symbol.rnl` with hierarchical drill-down).
- **Laylark 0.2 (`--check-level full --fail-on violation,unchecked` + offline `laylark assert`, `@pdk` root `maturity: "placeholder"`)**: **`49` satisfied, `0` violation, `0` unchecked, `0` waived, `0` skipped subcell assertions** (covering `param_match`, `count`, `symmetric`, `connected`, `isolated`, `width`, `space`, plus subcell `diffusion_contacts` and `cuts`).
- **Headless DRC (`pa-verify`)**: **`48` rules checked, `0` violations**.
- **Headless LVS (`pa-verify`, `--signoff`)**: **`MATCH`** (`6` ports `inn, inp, out, vbias, vdd, vss`, `5` devices `3 nch + 2 pch` matched against TOA-assembled `ckt`).

### Showcase Visuals

- [showcase/ota_5t_rnl.svg](showcase/ota_5t_rnl.svg) — RNL 0.4 explicit-coordinate 5T-OTA schematic vector render
- [showcase/ota_5t_tb_rnl.svg](showcase/ota_5t_tb_rnl.svg) — RNL 0.4 explicit-coordinate AC/OP testbench schematic instantiating `ifc/symbol.rnl`
- [showcase/ota_5t_laylark.png](showcase/ota_5t_laylark.png) — Laylark 0.2 annotated translucent light-theme layout render
- [showcase/summary.json](showcase/summary.json) — Machine-readable summary of all sealed hashes, metrics, and verification verdicts
- [library.source.jsonl](library.source.jsonl) — Standard `source/2` library index covering all 9 sealed TOA objects (including `mock180-tech`) for offline zero-config TOA Viewer dependency resolution
- [library.rnl.json](library.rnl.json) — Format 3 RNL library manifest linking `ifc/symbol.rnl`, `ckt`, and `tbn` for hierarchical viewing

## Reproducing End-to-End

With `plain-analog/tools` + `mock180` installed at `$PLAIN_ANALOG_HOME`:

```sh
# 1. Verify all 9 sealed TOA objects (no --mount required), library check, and Format 3 RNL library
toa --offline check examples/ota-5t-mock --types --json
toa --offline --no-workspace verify --types --json examples/ota-5t-mock
toa --offline --no-workspace export rnl examples/ota-5t-mock -o examples/ota-5t-mock/library.rnl.json --json
rnl check --manifest examples/ota-5t-mock/library.rnl.json --entry ckt_91e786c2c219a94c85650ac70f0899eeba6e737c/ota_5t.sp --offline
rnl check --manifest examples/ota-5t-mock/library.rnl.json --entry tbn_54ae9d7d3a2327389146f0d499c24f7d6889d2e4/tb_ac.sp --offline
python scripts/check_project.py --prefix "$PLAIN_ANALOG_HOME" --strict-rnl

# 2. Reproduce nominal ngspice 47 simulation
python scripts/run_flow.py sim \
  --lib examples/ota-5t-mock \
  --tpl tpl_1952bb5aed6aa41bb082e4be64954ba383cfc968 \
  --test ac_op/tt/nom --allow-analyze --run-id ota5t-tt

# 3. Reproduce Laylark 0.2 full build, offline assert, and layout render (no --mount required)
python scripts/run_flow.py layout \
  --lib examples/ota-5t-mock \
  --lay lay_08e772c6fc086425c2ac0e9867dbf0ba0066c8cb \
  --ckt ckt_91e786c2c219a94c85650ac70f0899eeba6e737c \
  --render --run-id ota5t-lay

# 4. Reproduce headless DRC & LVS via pa-verify (--signoff provenance checked)
python scripts/run_flow.py verify --signoff --kind both \
  --gds runs/ota5t-lay/out/layout.gds \
  --lib examples/ota-5t-mock \
  --lay lay_08e772c6fc086425c2ac0e9867dbf0ba0066c8cb \
  --ckt ckt_91e786c2c219a94c85650ac70f0899eeba6e737c \
  --top ota_5t --subckt ota_5t --run-id ota5t-ver
```
