# 01 — PDK Inspection, Devices, and Parameter Discipline

Every transistor dimension, corner name, layer number, and physical rule must come from the active PDK contract—never from memory or assumptions carried over from another process node.

## 1. Inspecting a `plain-analog-pdk/1` Pack

Every PlainAnalog PDK pack follows the `plain-analog-pdk/1` layout:

```text
<pdk-id>/
  pdk.json                  # Machine-readable stack, units, corners, tool paths
  devices.csv               # Device catalog: cell, model, terminals, W/L bounds
  SHA256SUMS                # Integrity checksums for pack verification
  frontend/{models,callbacks,symbols}/
  backend/{laylark,styles,samples}/
  stdcells/                 # 21 portable mixed-signal standard cells (+ native/ 82 BWP12T cells & 3-corner Liberty on mock180–mock28)
  verification/{drc,lvs,pex/stack.json}
```

PlainAnalog (`plain-analog/pdks v0.6.2`) ships **9 open PDK packs**: 6 clean-room MIT synthetic packs (`mock180`, `mock130`, `mock90`, `mock65`, `mock40`, `mock28`, powered by pinned OpenPDK BSIM4.8.1 across 5 corners `tt`/`ss`/`ff`/`sf`/`fs` with upstream `rpoly`/`mom`, noise, native Spectre `toplevel.scs` including `mc`, shared-diffusion multi-finger MOS support via the `mf` suite and `spice_nf_um`/`spice_um` callbacks with `m*nf` LVS matching, plus 82 native OpenSTD `BWP12T` standard cells with 3-corner Liberty and 21 portable aliases; see `docs/OPENPDK_MIGRATION.md` in `plain-analog/pdks` when upgrading earlier BSIM3 TOA templates to match `'Synthetic BSIM4.8.1 and passives from ted-team/openpdk'`) plus 3 zero-Magic Apache-2.0 open foundry packs (`sky130A`, `gf180mcuD`, and `ihp_sg13g2` 130 nm SiGe BiCMOS—simulated via the 4 built-in cross-platform `ngspice` OSDI compact-model plugins `psp103`, `psp103_nqs`, `r3_cmc`, `mosvar` exported via `NGSPICE_OSDI_DIR`), all carrying native TOA `lay` packaging, standardized RNL 0.4 device and power-pinned logic symbols (with `resolved_symbol`/`symbol_terminals`/`symbol_package` metadata in `catalog.json`; standard 4-terminal MOS devices across all 9 PDKs automatically select 3-terminal RNL symbols when the bulk terminal ties to supply/ground and stay 4-terminal for independent or reverse body bias—legacy schematics manually wiring the `B` pin can keep explicit `@SET-SYMBOL` per `docs/RNL_SYMBOLS.md` in `plain-analog/pdks`), and verified natively via `pa-verify` (`drc`, `lvs`, and 2.5D `pex` using `verification/pex/stack.json`). Mixed-signal blocks can instantiate the 21 portable `stdcells/` (combinational gates, `DFF`/`DFFR`/`DLATCH`/`MUX2`, `TAP`/`FILL`) consistently across all 9 PDKs via `stdcells/cells.sp`, `stdcells/symbols.rnl`, and `stdcells/cells.lyk` (or native `stdcells/native/cells.lyk` BWP12T rows with explicit `TAPCELL` body ties on `mock180`–`mock28`).

During **G0**, inspect the active PDK before writing any circuit or layout code:

```sh
python /path/to/plain-analog-pdks/pdk.py list --json
python /path/to/plain-analog-pdks/pdk.py show <pdk-id>
python /path/to/plain-analog-pdks/pdk.py device <pdk-id> nmos --json
python /path/to/plain-analog-pdks/pdk.py check <pdk-id> --hashes --json
```

### Cross-Host Out-of-Tree Private PDK Resolution

To keep `project.yaml` portable across remote Linux servers and Windows/macOS workstations without committing host-specific paths or proprietary PDK files, `scripts/check_project.py` and `scripts/run_flow.py` resolve the active PDK directory in strict precedence order:

1. Explicit CLI override (`--pdk <dir>` / `--pdk-path <dir>`)
2. `$PLAIN_ANALOG_PRIVATE_PDK_HOME/<pdk.id>`
3. `~/.plain-analog-private/pdks/<pdk.id>`
4. `project.yaml -> pdk.path` (optional fallback for single-host mounts)
5. `<toolchain.prefix>/pdks/<pdk.id>` (then `$PLAIN_ANALOG_HOME/pdks/<pdk.id>`, `~/.plain-analog/pdks/<pdk.id>`, `../pdks/<pdk.id>`)

Store read-only local mirrors of private foundry PDKs under `~/.plain-analog-private/pdks/<pdk.id>` (or set `PLAIN_ANALOG_PRIVATE_PDK_HOME`) so every developer and CI runner resolves the same `pdk.id` automatically. When mounting an external PDK that does not yet wrap a `pdk.json`, document its verified model file names, section names, terminal order, `W/L/nf` convention, `dbu`/`grid`, and layer table inside `PROJECT_BRIEF.md` (without committing proprietary PDK files or NDA-protected numbers into a public repository).

### L1 Zero-Download Client Stub Packs (`pack_kind: "stub"`)

For protected processes where models, GDS layouts, and verification decks stay strictly on a remote Seancer server, workstations only need a clean client stub pack (`pdk.json` with `"pack_kind": "stub"`, `"maturity": "placeholder"`, and `"capabilities": {"layout": {"laylark_root": "backend/laylark/stub"}}`). A stub pack contains only `pdk.json`, `devices.csv`, `SHA256SUMS`, `frontend/symbols/`, `stdcells/{catalog.json,cells.v,symbols.rnl}`, and `backend/laylark/stub/` (no local `frontend/models/`, `frontend/callbacks/`, `verification/lvs/device_map.json`, `backend/laylark/native/`, or GDS files). Both `scripts/check_project.py` and `scripts/run_flow.py` detect `pack_kind: "stub"` automatically, mount `@pdk` to `backend/laylark/stub`, keep local `laylark check` in `placeholder` maturity (reserving `production=true` for remote `layout.laylark-build@1`), skip local `device_map.json` rewriting, and chain `server_only` `layout_ref` and `pex_ref` handles across `layout` -> `verify` -> `sim`.

## 2. Parameter-Callback Discipline

- **Never fabricate derived device parameters.** Do not guess `ad`, `as`, `pd`, `ps`, `nrd`, `nrs`, `sa`, `sb`, or stress/LOD parameters when a PDK provides callbacks (`frontend/callbacks/`) or a subcircuit wrapper that computes them from `(w, l, nf, m)`.
- **Stay inside legal characterization bounds.** Check `devices.csv` and model binning limits (`Wmin`/`Wmax`, `Lmin`/`Lmax`, integer `nf >= 1`, `m >= 1`) before running sizing sweeps. Dimensions outside model bins silently extrapolate invalid physics.
- **Snap physical dimensions to the manufacturing grid.** In Laylark 0.2, snap computed coordinates, widths, and pitches with `round(x, GRID)`, `floor(x, GRID)`, or `ceil(x, GRID)` (using exact rational `num`, never `float`).

## 3. `W / L / nf` Width-Per-Finger vs Total-Width Verification Rule

One of the highest-frequency analog design bugs across simulators and PDKs is a factor-of-`nf` mismatch between schematic netlists and layout PCells. Enforce this four-step check on every PDK at **G0** and on every block at **G2** and **G4**:

1. **Check the SPICE model / subcircuit convention**: Does the model card or device wrapper interpret `w` as **total width** (`W_total = w`, finger width `= w / nf`) or **width per finger** (`w_finger = w`, total width `= w * nf`)?
2. **Check the Laylark PCell signature**: Does `tech.nmos(w, l, nf=1, ...)` expect total width or per-finger width, and how does it annotate the `device(...)` record?
3. **Check the LVS extraction deck**: Verify how `verification/lvs/` sums parallel fingers (`nf`) and multipliers (`m`) when comparing extracted GDS against the assembled netlist.
4. **Enforce with assertions and LVS**:
   - Document the verified `W / L / nf` mapping explicitly in `PROJECT_BRIEF.md`. For example, **`mock180`** (and the other 5 MIT OpenPDK mock packs `mock130`–`mock28`) follows the OpenPDK convention where `Tech.nch(w, l, nf)` / `Tech.pch(w, l, nf)` take **`w` = total width** (whereas `Tech.NMOS(w, l, nf)` / `Tech.PMOS(w, l, nf)` accept width per finger; callbacks expose both `spice_um` and `spice_nf_um` for shared-diffusion multi-finger layouts), and `pa-verify lvs` on `mock180`–`mock28` verifies both flat single-finger SPICE devices (`w=... l=...`) and shared-diffusion multi-finger `m*nf` MOS devices against extracted gate rectangles.
   - Use Laylark `assert_param_match(...)` against the bound logical netlist (`netlist("sch")`) during **G4**, and confirm zero parameter mismatches in official LVS.

## 4. Metal-Stack & Layer Alignment Rule

- **Match `dbu` and `grid` exactly**: Bind `@entry(tech=..., dbu=Tech.dbu, grid=Tech.grid)` from the PDK class (for example, `mock180` uses `1P4M`, `dbu = 1 * nm`, `grid = 5 * nm`, `vdd = 1.8 V`, with `maturity: "placeholder"`).
- **Abstract layers in portable cells**: Define an `@abstract` `BaseTech` interface declaring logical layers (`l_m1`, `l_m2`, `l_m3`, `l_m4`, etc.) and device methods (`nch`, `pch`, `rpoly`, `mom`, `via`, `tap`). Keep raw GDS `(layer, datatype)` numbers strictly inside the concrete PDK implementation class, never hardcoded inside reusable circuit layout cells.
- **Declare connectivity and pin layers cleanly**: Every conductor layer used with `net=` or `pin(...)` must appear in the concrete class's `connectivity(conductors=[...], connect=[...], pin_map={...})` table so Laylark emits zero `warning:unmodeled-connectivity-layer` warnings and `assert_connected` / `assert_isolated` reflect true electrical continuity.
- **Verify pin, well, and bulk taps against LVS**: Confirm whether the LVS deck expects port text labels on metal drawing layers (for example `mock180` reads GDS text directly on `M1`–`M4`, written via `place(pin(net, layer=t.l_m2, shape=pad), render_pin=False)` + `place(text(..., net), layer=t.l_m2)`) or dedicated pin layers, and include physical substrate/well taps (`t.tap(False)` tied to `vss`, `t.tap(True)` tied to `vdd` inside a continuous `l_nw` well) so physical bulk extraction matches schematic `B` terminals.
- **Canonical `@pdk` Laylark binding (concrete open-PDK TOA default vs Mode B `external`)**: All `.lyk` sources load PDK modules from `@pdk/...` (`load("@pdk/tech.lyk", "Tech")`). For open-source PDKs (`mock*`, `sky130A`, `gf180mcuD`, `ihp_sg13g2`), default to concrete TOA binding `uses: { pdk: lay_<pdk_hash> }` (from `pdk.json -> toa.laylark_tech`, with `object_path: "toa/lay_<pdk_hash>"`), resolved via `<pdks_root>/library.source.jsonl` (or legacy `<pdk>/toa/library.source.jsonl`, or a single-object record for standalone unpacked packs) in a project-root `workspace.source.jsonl` without `--mount`. For commercial NDA PDKs or cross-process portable templates, declare Mode B `uses: { pdk: external }`: `scripts/run_flow.py layout` mounts `pdk=<pdk>/<laylark_root>` automatically (reading `laylark_root` from `pdk.json`, defaulting to `backend/laylark` or `backend/laylark/tech`), while preserving backwards-compatible `native=<pdk>/backend/laylark/native` mounting whenever a legacy `lay.yaml` declares `native: external`. Keep `frontend/models/`, `verification/`, and `callbacks/` in the `plain-analog-pdk/1` pack (`dependencies.file`) rather than sealing them as TOA `doc` objects.

## 5. Declarative LVS Device Map (`verification/lvs/device_map.json`)

When an external PDK instantiates macro-model subcircuits or raw Spectre device calls whose schematic names/parameters differ from the target LVS deck, supply an optional `verification/lvs/device_map.json` (or `execution.lvs.device_map` in `project.yaml`, or `--device-map`). `scripts/run_flow.py` applies this map **strictly to the copied CDL/SPICE netlist handed to LVS**—original schematic files and Spectre simulation bundles remain completely untouched.

### Schema (`plain-analog-lvs-device-map/1`)

```json
{
  "schema": "plain-analog-lvs-device-map/1",
  "source_stubs": {
    "hv_mos_lvs_subckt": ["d", "g", "s", "b"]
  },
  "mappings": {
    "res_macro": {
      "prefix": "R",
      "lvs_device": "rpoly_lvs",
      "terminals": 3,
      "drop_params": ["sa", "sb"],
      "rename_params": {"wr": "w", "lr": "l"},
      "param_transforms": [
        {
          "op": "scaled_ratio",
          "out": "r",
          "scale": 100.0,
          "num": "l",
          "den": "w",
          "overwrite": false,
          "unit": "",
          "format": ".6g"
        }
      ],
      "append_params": {"m": "1"}
    },
    "hv_mos_macro": {
      "prefix": "X",
      "lvs_device": "hv_mos_lvs_subckt",
      "terminals": 4,
      "stub_pins": ["d", "g", "s", "b"]
    }
  }
}
```

### Supported Fields & Normalization Behavior

- **Top-level keys**:
  - `schema`: `"plain-analog-lvs-device-map/1"`.
  - `mappings` (alias `devices`): object mapping lowercase-matched source model/subcircuit names to rule objects.
  - `source_stubs` (optional): object mapping `<macro_name>` to an ordered list of stub port names (`["p1", "p2", ...]`).
- **Per-rule keys**:
  - `prefix` (alias `lvs_prefix`): target LVS instance letter (`M`, `R`, `C`, `D`, `Q`, or `X`; defaults to `X` when `kind: "subckt"` or `subckt: true`, otherwise `M`). Existing instances already starting with `prefix` keep their name; `X -> X` rules preserve the `X` prefix and CDL `/` delimiter.
  - `lvs_device` (aliases `lvs_subckt`, `target`, `to`, `device`): target LVS primitive or subcircuit name.
  - `terminals` (optional): expected pin count enforced before rewriting.
  - `drop_params` / `rename_params` / `append_params` (optional): case-insensitive (`$`-stripped) parameter removal, renaming, and literal additions.
  - `param_transforms` (alias `transforms`, optional): ordered list of pure numeric transforms evaluated from pre-drop (or post-rename) parameter values with SPICE/Spectre SI-unit parsing (`a`, `f`, `p`, `n`, `u`, `m`, `k`, `meg`/`M`, `G`, `T`, plus scientific notation). All ops share common fields `out` (output parameter name), `scale` (finite float; required on `scaled_ratio`, defaults to `1.0` on `product`/`perimeter`), `overwrite` (default `false`; skips if `out` already exists), `unit` (`""` scalar default, `"si"` auto-SI suffix, or an explicit SI suffix such as `"u"`/`"p"`/`"k"`), and `format` (Python float format spec, default `".6g"`). Supported `op` values:
    - `scaled_ratio`: computes `scale * num / den` (`num` and `den` default to `1.0` when omitted; safely skipped if a referenced parameter is missing, non-numeric, or `den == 0`).
    - `product`: computes `scale * a * b` (or `scale * prod(inputs)` when `"inputs": ["w", "l", ...]` is given; safely skipped if any operand is missing or non-numeric). Useful for derived area parameters (e.g., `{"op": "product", "out": "A", "a": "w", "b": "l", "scale": 1.0}`).
    - `perimeter`: computes `scale * 2.0 * (a + b)` (accepts `"a"` + `"b"` or a 2-element `"inputs": ["w", "l"]`; safely skipped if either operand is missing or non-numeric). Useful for derived perimeter parameters (e.g., `{"op": "perimeter", "out": "P", "a": "w", "b": "l", "scale": 1.0}`).
  - `stub_pins` (optional): ordered port list on an `X`-target rule (`["p1", "p2", ...]`), overriding or supplementing top-level `source_stubs`.
- **Black-box `.SUBCKT` stub emission**: For every mapped `X`-target macro referenced in the translated CDL that declares `stub_pins` or appears in `source_stubs` and is not already defined via `.SUBCKT` / `subckt` in the netlist, `run_flow.py` appends `.SUBCKT <macro_name> <p1> <p2> ...` / `.ENDS` (placed before a trailing `.END` if present).
- **Spectre-style instance normalization (LVS output only)**: Before rule lookup, `run_flow.py` joins trailing `\` continuations and normalizes raw Spectre-style parenthesized device calls (`M0 (d g s b) model w=1u l=0.5u`, `R1 (a b sub) res_model w=2u l=10u`, as well as `D`/`C`/`Q`/`X` calls) into flat SPICE/CDL pin syntax while leaving user-defined `.SUBCKT` / `subckt` blocks intact.

