# ota-5t Interface

Five-transistor single-ended differential operational transconductance amplifier interface targeting `mock180`.

- `inp` / `inn`: differential input voltage pair (`out` rises when `inp > inn`).
- `out`: single-ended high-impedance output node.
- `vbias`: NMOS tail current source gate bias voltage.
- `vdd` / `vss`: positive supply (`1.8 V`) and ground reference rails.
