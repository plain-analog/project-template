# Reference Example: 5-Transistor Differential OTA (`ota-5t-mock`)

A complete, cryptographically sealed **TOA 0.3** reference library demonstrating the full PlainAnalog open-source analog IC flow on a 5-transistor CMOS operational transconductance amplifier (`ota_5t`) targeting the clean-room MIT **`mock180`** reference PDK (`1P4M`, `dbu = 1 * nm`, `grid = 5 * nm`, `vdd = 1.8 V`, `maturity: placeholder`).

## Sealed TOA 0.3 Objects

| Object Name | Type | Purpose |
| --- | --- | --- |
| `ifc_22f0a7346c98a04d61d5ed327883fd80014654a7` | `ifc` | Frozen module contract (`ota-5t`) with ports `inp`, `inn`, `out`, `vbias`, `vdd`, `vss` |
| `ckt_18cda3144850e9bbc542b6b522ff85e781fef884` | `ckt` | Transistor-level SPICE netlist (`nch` / `pch`, total-width `w`, single-finger LVS-compatible) with solved RNL 0.4 schematic (`0` errors / violations / warnings) |
| `tbn_613d9beba0ffde63578d68bfd7a6a91e418f22cd` | `tbn` | AC open-loop + DC OP testbench (`ngspice` `nutascii`, matched `ibias = 40 uA` replica bias) + dialect-tolerant `ngspice`/`Spectre` Python stdlib analyzer |
| `tpl_04f02313aa0b00dc8753c173a07457856e72bc74` | `tpl` | Test plan covering `tt`/`ss`/`ff` at `27 C` plus `ss`/`ff` at `-40 C` and `125 C` (`models.lib`) |
| `lay_95064a79cb7e819ead17264e5c73a2f6c1836f79` | `lay` | Symmetric two-row Laylark 0.2 layout generator bound via external `@pdk` placeholder slot (`Tech`), `49` full assertions |
| `evd_e58b65e00008f4fef883a2c93b86ba2756bbadf2` | `evd` | Sealed `ngspice 47` evidence (`ac_op/tt/nom`) + Laylark/DRC/LVS physical signoff summary |
| `evd_8d1d8ec87751b0db4124b0be773149586cdc5c86` | `evd` | Sealed `ngspice 47` evidence (`ac_op/ss/nom`) |
| `evd_7acedfcead8f2281d7e988f91581388fe5826399` | `evd` | Sealed `ngspice 47` evidence (`ac_op/ff/nom`) |

## Verified Results (`ngspice 47` + `laylark 0.2` + `pa-verify`)

### Simulation Corners (`vdd = 1.8 V`, `vcm = 0.9 V`, `ibias = 40 uA`, `cload = 1 pF`)

| Corner | Temp | DC Gain (`>= 30 dB`) | UGBW (`>= 20 MHz`) | Phase Margin (`>= 60 deg`) | `Idd` (`<= 100 uA`) | `Vout_dc` (`0.4..1.4 V`) | Sealed Evidence |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `tt` | `27 C` | **43.70 dB** | **48.07 MHz** | **82.40 deg** | **38.83 uA** | **0.9014 V** | `evd_e58b65e00008f4fef883a2c93b86ba2756bbadf2` |
| `ss` | `27 C` | **43.73 dB** | **42.82 MHz** | **81.87 deg** | **37.16 uA** | **0.9010 V** | `evd_8d1d8ec87751b0db4124b0be773149586cdc5c86` |
| `ff` | `27 C` | **43.58 dB** | **52.04 MHz** | **82.71 deg** | **39.39 uA** | **0.9019 V** | `evd_7acedfcead8f2281d7e988f91581388fe5826399` |
| `ss/cold` | `-40 C` | **43.70 dB** | **52.13 MHz** | **82.41 deg** | **38.32 uA** | **0.9012 V** | PVT check (`tpl_04f023...`) |
| `ss/hot` | `125 C` | **43.66 dB** | **32.42 MHz** | **81.29 deg** | **33.65 uA** | **0.9007 V** | PVT check (`tpl_04f023...`) |
| `ff/cold` | `-40 C` | **43.54 dB** | **62.09 MHz** | **82.96 deg** | **39.47 uA** | **0.9021 V** | PVT check (`tpl_04f023...`) |
| `ff/hot` | `125 C` | **43.36 dB** | **41.55 MHz** | **82.51 deg** | **39.08 uA** | **0.9017 V** | PVT check (`tpl_04f023...`) |

### Physical & Schematic Verification

- **RNL 0.4 (`rnl check`)**: `0` errors, `0` violations, `0` warnings (`1` expected rail unroute hint).
- **Laylark 0.2 (`--check-level full --fail-on violation,unchecked` + offline `laylark assert`, `@pdk` root `maturity: "placeholder"`)**: **`49` satisfied, `0` violation, `0` unchecked, `0` waived, `0` skipped subcell assertions** (covering `param_match`, `count`, `symmetric`, `connected`, `isolated`, `width`, `space`, plus subcell `diffusion_contacts` and `cuts`).
- **Headless DRC (`pa-verify`)**: **`48` rules checked, `0` violations**.
- **Headless LVS (`pa-verify`)**: **`MATCH`** (`6` ports `inn, inp, out, vbias, vdd, vss`, `5` devices `3 nch + 2 pch` matched against TOA-assembled `ckt`).

### Showcase Visuals

- [showcase/ota_5t_rnl.svg](showcase/ota_5t_rnl.svg) — RNL 0.4 solved schematic vector render
- [showcase/ota_5t_laylark.png](showcase/ota_5t_laylark.png) — Laylark 0.2 annotated translucent light-theme layout render
- [showcase/summary.json](showcase/summary.json) — Machine-readable summary of all sealed hashes, metrics, and verification verdicts

## Reproducing End-to-End

With `plain-analog/tools` + `mock180` installed at `$PLAIN_ANALOG_HOME`:

```sh
# 1. Verify all sealed TOA objects and RNL schematic
toa --offline --no-workspace verify --types --json examples/ota-5t-mock
rnl check examples/ota-5t-mock/ckt_18cda3144850e9bbc542b6b522ff85e781fef884/ota_5t.sp

# 2. Reproduce nominal ngspice 47 simulation
python scripts/run_flow.py sim \
  --lib examples/ota-5t-mock \
  --tpl tpl_04f02313aa0b00dc8753c173a07457856e72bc74 \
  --test ac_op/tt/nom --allow-analyze --run-id ota5t-tt

# 3. Reproduce Laylark 0.2 full build, offline assert, and layout render
python scripts/run_flow.py layout \
  --lib examples/ota-5t-mock \
  --lay lay_95064a79cb7e819ead17264e5c73a2f6c1836f79 \
  --ckt ckt_18cda3144850e9bbc542b6b522ff85e781fef884 \
  --render --run-id ota5t-lay

# 4. Reproduce headless DRC & LVS via pa-verify
python scripts/run_flow.py verify --kind both \
  --gds runs/ota5t-lay/out/layout.gds \
  --lib examples/ota-5t-mock \
  --ckt ckt_18cda3144850e9bbc542b6b522ff85e781fef884 \
  --top ota_5t --subckt ota_5t --run-id ota5t-ver
```
