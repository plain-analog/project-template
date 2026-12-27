# Behavioral Models & System Budgets

Place Gate **G1** analytical scripts, link/noise/power budgets, and behavioral simulation models (Python, MATLAB, Verilog-A, or ideal SPICE prototypes) in this directory.

- Behavioral models inform sizing and freeze block `ifc` contracts at **G1**.
- From Gate **G2** onward, behavioral or ideal devices are strictly forbidden inside transistor-level DUT `ckt` objects (see `docs/03-stage-gates-and-guardrails.md`).
