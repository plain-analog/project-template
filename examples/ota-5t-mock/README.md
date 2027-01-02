# Reference Example: 5-Transistor Differential OTA (`ota-5t-mock`)

A complete, self-contained, cryptographically sealed **TOA 0.3** reference library demonstrating the full PlainAnalog open-source analog IC flow on a 5-transistor CMOS operational transconductance amplifier (`ota_5t`) targeting the clean-room MIT **`mock180`** reference PDK (`plain-analog/pdks v0.5.0`, OpenPDK BSIM4.8.1, `1P4M`, `dbu = 1 * nm`, `grid = 5 * nm`, `vdd = 1.8 V`, `maturity: placeholder`). Because this example bundles the sealed `mock180` technology object (`lay_d9a871c2c6b700746f41b89b8e07bf884bcaf3aa`) and `library.source.jsonl`, opening `examples/ota-5t-mock/` directly in TOA Viewer resolves `@pdk` and renders the layout via **Open Laylark** with zero mount dialogs. In TOA Viewer, click **Open RNL** on **`tpl_dbb9d4304c272893c24b467c6947d8bb9bdf6479`** to drill directly from `X0` in `tb_ac.sp` into the `ota_5t.sp` schematic (opening `tbn` alone displays `X0` only as its `ifc/symbol.rnl` symbol).

## Sealed TOA 0.3 Objects

| Object Name | Type | Purpose |
| --- | --- | --- |
| `ifc_21cf1240c1bc6dc6a1df32c5a24e9cab84c349b6` | `ifc` | Frozen module contract (`ota-5t`) with 6 ports (`inp`, `inn`, `out`, `vbias`, `vdd`, `vss`) and port-matched `symbol.rnl` |
| `ckt_eed5b14121559a5059219a5aeacc9a4e2024c7f1` | `ckt` | Transistor-level SPICE netlist (`nch` / `pch`, OpenPDK BSIM4.8.1 `models.lib`, total-width `w`, single-finger LVS-compatible) with explicit-coordinate RNL 0.4 schematic + `@AS` semantics (`0` errors / violations / warnings / hints) |
| `tbn_54ae9d7d3a2327389146f0d499c24f7d6889d2e4` | `tbn` | AC open-loop + DC OP testbench (`ngspice` `nutascii`, matched `ibias = 40 uA` replica bias) with explicit-coordinate RNL 0.4 schematic instantiating `ifc/symbol.rnl` + dialect-tolerant `ngspice`/`Spectre` Python stdlib analyzer |
| `tpl_dbb9d4304c272893c24b467c6947d8bb9bdf6479` | `tpl` | Test plan covering `tt`/`ss`/`ff` at `27 C` plus `ss`/`ff` at `-40 C` and `125 C` (`models.lib`, OpenPDK BSIM4.8.1) |
| `lay_d9a871c2c6b700746f41b89b8e07bf884bcaf3aa` | `lay` | Sealed `mock180` Laylark 0.2 technology & device library (`Devices` -> `BaseTech`, `Tech` -> `Devices`, plus `viewer.styles.json`) |
| `lay_d80fcb77a85caa1f5519cebb726ee48bb996a495` | `lay` | Symmetric two-row Laylark 0.2 layout generator bound concretely via `uses: {pdk: lay_d9a871c2c6b700746f41b89b8e07bf884bcaf3aa}` (`src/main.lyk` unchanged with `load("@pdk/tech.lyk", "Tech")`), `49` full assertions |
| `evd_68469b73f9aba6e0505677f80d10ed9a0212f700` | `evd` | Sealed `ngspice 47` evidence (`ac_op/tt/nom`, `mock180 v0.5.0`) + Laylark/DRC/LVS/PEX physical signoff summary |
| `evd_9f229720665f993a730c2ce5a7bbb9e5fc90fbb7` | `evd` | Sealed `ngspice 47` evidence (`ac_op/ss/nom`, `mock180 v0.5.0`) |
| `evd_221476107e7b408e6760fbc546737ca9c99daf0a` | `evd` | Sealed `ngspice 47` evidence (`ac_op/ff/nom`, `mock180 v0.5.0`) |

## Verified Results (`mock180 v0.5.0` BSIM4.8.1 + `ngspice 47` + `laylark 0.2` + `pa-verify`)

### Simulation Corners (`vdd = 1.8 V`, `vcm = 0.9 V`, `ibias = 40 uA`, `cload = 1 pF`)

| Corner | Temp | DC Gain (`>= 30 dB`) | UGBW (`>= 20 MHz`) | Phase Margin (`>= 60 deg`) | `Idd` (`<= 100 uA`) | `Vout_dc` (`0.4..1.4 V`) | Sealed Evidence |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `tt` | `27 C` | **40.03 dB** | **40.23 MHz** | **82.12 deg** | **38.53 uA** | **0.9013 V** | `evd_68469b73f9aba6e0505677f80d10ed9a0212f700` |
| `ss` | `27 C` | **40.57 dB** | **40.20 MHz** | **81.91 deg** | **38.29 uA** | **0.9009 V** | `evd_9f229720665f993a730c2ce5a7bbb9e5fc90fbb7` |
| `ff` | `27 C` | **39.48 dB** | **40.10 MHz** | **82.28 deg** | **38.73 uA** | **0.9017 V** | `evd_221476107e7b408e6760fbc546737ca9c99daf0a` |
| `ss/cold` | `-40 C` | **41.48 dB** | **48.78 MHz** | **81.95 deg** | **38.26 uA** | **0.9011 V** | PVT check (`tpl_dbb9d4...`) |
| `ss/hot` | `125 C` | **39.90 dB** | **33.32 MHz** | **81.43 deg** | **37.89 uA** | **0.9006 V** | PVT check (`tpl_dbb9d4...`) |
| `ff/cold` | `-40 C` | **41.00 dB** | **50.06 MHz** | **82.05 deg** | **38.68 uA** | **0.9017 V** | PVT check (`tpl_dbb9d4...`) |
| `ff/hot` | `125 C` | **38.08 dB** | **32.39 MHz** | **82.27 deg** | **38.75 uA** | **0.9016 V** | PVT check (`tpl_dbb9d4...`) |

### Physical & Schematic Verification

- **RNL 0.4 (`library.rnl.json` Format 3 manifest)**: `0` errors, `0` violations, `0` warnings, `0` hints across both `ota_5t.sp` (`ckt`) and `tb_ac.sp` (`tbn` instantiating `ifc/symbol.rnl` with hierarchical drill-down).
- **Laylark 0.2 (`--check-level full --fail-on violation,unchecked` + offline `laylark assert`, `@pdk` root `maturity: "placeholder"`)**: **`49` satisfied, `0` violation, `0` unchecked, `0` waived, `0` skipped subcell assertions** (covering `param_match`, `count`, `symmetric`, `connected`, `isolated`, `width`, `space`, plus subcell `diffusion_contacts` and `cuts`).
- **Headless DRC (`pa-verify`)**: **`48` rules checked, `0` violations**.
- **Headless LVS (`pa-verify`, `--signoff`)**: **`MATCH`** (`6` ports `inn, inp, out, vbias, vdd, vss`, `5` devices `3 nch + 2 pch` matched against TOA-assembled `ckt`).
- **Headless 2.5D RC PEX (`pa-verify pex --mode rc`)**: **`13` nets extracted**, `23.96 fF` total parasitic capacitance (`16` capacitors, `5` resistors, `coupling: true`).

### Showcase Visuals

- [showcase/ota_5t_rnl.svg](showcase/ota_5t_rnl.svg) — RNL 0.4 explicit-coordinate 5T-OTA schematic vector render
- [showcase/ota_5t_tb_rnl.svg](showcase/ota_5t_tb_rnl.svg) — RNL 0.4 explicit-coordinate AC/OP testbench schematic instantiating `ifc/symbol.rnl`
- [showcase/ota_5t_laylark.png](showcase/ota_5t_laylark.png) — Laylark 0.2 annotated translucent light-theme layout render
- [showcase/summary.json](showcase/summary.json) — Machine-readable summary of all sealed hashes, metrics, and verification verdicts
- [library.source.jsonl](library.source.jsonl) — Standard `source/2` library index covering all 9 sealed TOA objects (including `mock180-tech`) for offline zero-config TOA Viewer dependency resolution
- [library.rnl.json](library.rnl.json) — Format 3 RNL library manifest linking `ifc/symbol.rnl`, `ckt`, and `tbn` for hierarchical viewing

## Reproducing End-to-End

With `plain-analog/tools` + `mock180 v0.5.0` installed at `$PLAIN_ANALOG_HOME`:

```sh
# 1. Verify all 9 sealed TOA objects (no --mount required), library check, and Format 3 RNL library
toa --offline check examples/ota-5t-mock --types --json
toa --offline --no-workspace verify --types --json examples/ota-5t-mock
toa --offline --no-workspace export rnl examples/ota-5t-mock -o examples/ota-5t-mock/library.rnl.json --json
rnl check --manifest examples/ota-5t-mock/library.rnl.json --entry ckt_eed5b14121559a5059219a5aeacc9a4e2024c7f1/ota_5t.sp --offline
rnl check --manifest examples/ota-5t-mock/library.rnl.json --entry tbn_54ae9d7d3a2327389146f0d499c24f7d6889d2e4/tb_ac.sp --offline
python scripts/check_project.py --prefix "$PLAIN_ANALOG_HOME" --strict-rnl

# 2. Reproduce nominal ngspice 47 simulation
python scripts/run_flow.py sim \
  --lib examples/ota-5t-mock \
  --tpl tpl_dbb9d4304c272893c24b467c6947d8bb9bdf6479 \
  --test ac_op/tt/nom --allow-analyze --run-id ota5t-tt

# 3. Reproduce Laylark 0.2 full build, offline assert, and layout render (no --mount required)
python scripts/run_flow.py layout \
  --lib examples/ota-5t-mock \
  --lay lay_d80fcb77a85caa1f5519cebb726ee48bb996a495 \
  --ckt ckt_eed5b14121559a5059219a5aeacc9a4e2024c7f1 \
  --render --run-id ota5t-lay

# 4. Reproduce headless DRC, LVS, and 2.5D RC PEX via pa-verify (--signoff provenance checked)
python scripts/run_flow.py verify --signoff --kind all \
  --gds runs/ota5t-lay/out/layout.gds \
  --lib examples/ota-5t-mock \
  --lay lay_d80fcb77a85caa1f5519cebb726ee48bb996a495 \
  --ckt ckt_eed5b14121559a5059219a5aeacc9a4e2024c7f1 \
  --top ota_5t --subckt ota_5t --run-id ota5t-ver
```
