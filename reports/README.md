# Evidence-Backed Design & Audit Reports

Store Gate signoff reports, red-team audit findings, coordinator triage logs, and spec comparison tables here.

- Every numeric claim in a report must cite a sealed TOA evidence object (`evd_<40-hex>`), along with the exact `ckt_<40-hex>` and (from G4 onward) `lay_<40-hex>` hashes.
- Use the templates in `docs/04-review-and-reporting.md`.
- Keep raw waveforms and local run folders under `runs/` (gitignored), not in `reports/`.
