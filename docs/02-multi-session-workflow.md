# 02 — Multi-Session Workflow & Governance

Complex analog IC design spans architectural trade-offs, multi-round sizing, schematic cleanup, layout iterations, and signoff verification. PlainAnalog structures AI-assisted work into **one Project Coordinator**, **long-lived Persistent Domain Tracks**, and **one-shot Isolated Subagents**.

## 1. Session Topology

| Role | Lifecycle | Owns | Why |
| --- | --- | --- | --- |
| **Project Coordinator** | Main persistent session | `STATE.yaml`, `PROJECT_BRIEF.md`, gate transitions (`G0`–`G5`), `ifc` freeze signoff, review triage | Single point of architectural coherence and human communication |
| **Architecture & Modeling Track** | Persistent track | `models/`, `specs/targets.yaml`, block partitioning, `ifc` drafts (with `symbol.rnl`) | Retains system budget trade-offs across block revisions |
| **Frontend & RNL Track** *(1 per major block)* | Persistent track | `ckt` netlists, `tbn` testbenches, RNL 0.4 `@AS` drawings, `tpl`, pre-sim `evd` | Preserves operating-point intuition, sizing history, and corner debug state |
| **Backend, Laylark & Signoff Track** | Persistent track | `lay` Laylark 0.2 generators, intent assertions, DRC/LVS/PEX, post-sim `evd` | Preserves floorplan choices, grid constraints, and parasitic debug context |
| **Independent Red-Team Audit** | One-shot isolated subagent | Read-only audit report against `docs/04-review-and-reporting.md` | Fresh eyes with zero author bias or sunk-cost attachment |
| **Reporting & Docs Helper** | One-shot isolated subagent | Evidence-backed spec comparison tables, README/release summaries | Fast bounded deliverable without polluting design-track context |

## 2. Persistent Domain Track Discipline

- **Never spawn throwaway subagents for iterative design loops.** Multi-round circuit sizing, RNL refinement, Laylark routing, or DRC/LVS debugging must stay inside the assigned persistent track session so prior trade-offs, failed hypotheses, and incremental caches are not lost.
- **Strict file ownership boundaries:** Only one track edits a given block's draft directory at a time. The Coordinator resolves cross-block interface changes by drafting a new `ifc` generation and notifying affected tracks explicitly.
- **Contract-first handoffs:** Tracks hand off sealed TOA object names (`ifc_<40-hex>`, `ckt_<40-hex>`, `lay_<40-hex>`, `evd_<40-hex>`) recorded in `STATE.yaml`, never informal descriptions or untracked local file paths.

## 3. Coordinator Review-Finding Interception Principle

High-intensity independent code and design reviews routinely over-index on theoretical edge cases or late-stage requirements that do not fit the current gate. Left unchecked, blind remediation introduces defensive bloat and endless review-fix loops.

Whenever the Coordinator receives findings from a red-team audit or automated review, the Coordinator **MUST intercept and triage every finding individually** before dispatching any edit:

1. **Classify each finding into one of three dispositions:**
   - **Accept (`P0` / `P1` Real Defect):** Genuine physical, electrical, verification, anti-cheating, TOA/RNL/Laylark correctness, or NDA/safety defect relevant to the current gate. Dispatch back to the owning persistent track to fix.
   - **Defer (Later Gate):** Valid concern (for example, top-level ESD/padring or PEX corners during `G2` block pre-sim) that belongs to a later gate. Record in `STATE.yaml` under `open_risks` with target gate; do not block the current gate.
   - **Reject (Over-Defensive / Out of Scope):** Speculative corner case, stylistic churn, or redundant defensive boilerplate that adds complexity without addressing a realistic failure mode. Log the concise technical rationale in `STATE.yaml` (`triage_log`) and close without modifying code.
2. **Never blindly fix everything.** Every fix must justify its engineering cost against the active gate's exit criteria.
3. **Prevent infinite review loops.** Re-verify only accepted `P0`/`P1` fixes; do not re-run broad open-ended reviews repeatedly once exit criteria and P0/P1 defects are closed.
4. **Escalate ambiguity to the human owner.** If a finding sits on the boundary between a real physical risk and over-defensive noise, pause and ask the human owner to decide rather than silently adding extra complexity.
