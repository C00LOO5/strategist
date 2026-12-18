# T3 Strategist v0.2.0

T3 Edition for Windows. This incremental release adds difficulty controls to the existing local, subscription-aware T3 orchestrator.

## New since v0.1.0

- Choose difficulty 0 through 5 for planning and review. Level 2 is the configurable default. Risk is assessed separately. Workers still route dynamically by task and available quota.
- Inspect and customize the planner and reviewer lists, efforts and review preferences with `strat config presets`. Run `strat config presets edit 3` to preview and save changes interactively.
- Planners can ask for clarification or recommend a higher level. Escalation requires explicit approval. Both paths share a single follow-up planning allowance. Requesting the planner model for implementation uses a separately admitted dispatch.
- The router retains caller requirements for planning and applies whole-change requirements to correction and review. High-risk work requires independent review. An implementation or correction model cannot review its own work.
- Strategy-specific planner schemas distinguish executable plans from escalation requests. Worker IDs and dependency references accept up to 64 permitted characters. Contradictory escalation metadata still fails validation.
- Workflow records and reports carry difficulty information. Planner and reviewer launches use Auto even when an eligible OpenCode Go implementation has Full Access.

## Upgrade and verification

Follow the README upgrade instructions. Existing registries without presets keep role-based routing until you opt in with `strat config presets reset --all`. This restores only preset lists and review policies, leaving provider, billing and resource settings intact. Existing workflow snapshots retain their saved choices.

Dry runs, quota and billing admission, explicit live authorization, bounded approval waiting, SQLite receipts, recovery and local reports continue from v0.1.0. The release suite covers these paths offline. Earlier controlled live checks exercised planning, implementation and independent review. Corrected execution after an approved difficulty increase still needs live verification.

## Limits

T3 Code is required for live execution. Auto cannot guarantee read-only behaviour and strict isolation is unavailable. Optional OpenCode Go Full Access has no project confinement. Provider approvals may need human intervention. Runtime eligibility can override preferences. Subscription savings are unquantified and provider charges remain possible. The inspected T3 interfaces do not provide automated deletion of individual threads.
