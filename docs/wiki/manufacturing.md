# Manufacturing

Toolset: `manufacturing`. Skill: [kicad-manufacture](../../.claude/skills/kicad-manufacture/SKILL.md). Fab rules run
through `propose_fab_rules`, `confirm_fab_rules` and `check_fab_rules`; the export is
`export_manufacturing_package`. The board is not done before [Done means PASS](done-means-pass.md). Known facts:
[docs/known-facts/geometry-and-kicad-tools.md](../known-facts/geometry-and-kicad-tools.md).

## Fab export notes (`kicad-cli` 10, field-project lessons)

Practice lessons from one 2-layer KiCad 10.0.7 board, not vendor documentation:

`export_manufacturing_package` runs the checks before an order on what it wrote and puts `boardproof_report.html` beside the files, for the owner to open. `export_manufacturing_package` already writes the Gerber and drill files and the fab's BOM and CPL columns: never remap or edit them by hand, and give rotations to that call as its rotation corrections.

- **Gerbers and drill:** `F.Cu`, `B.Cu`, `F.Paste`, `B.Paste`, `F.Silkscreen`, `B.Silkscreen`, `F.Mask`, `B.Mask`, `Edge.Cuts`; Excellon drill, mm units, separate plated and non-plated files.
- **BOM:** fields `Value`, `Reference`, `Footprint`, `LCSC` labelled `Comment`, `Designator`, `Footprint`, `LCSC Part #`. Group by part number **plus footprint** (otherwise equal values in 1206 and 0603 land in one row); exclude DNP. Mark testpoints as not in the BOM (`set_symbol_flags` clears their BOM flag). Net ties and jumpers have no part number: list them separately.
- **CPL:** position file as CSV, mm, both sides, DNP excluded, remapped to the fab's columns (`designator`, `mid X`, `mid Y`, `layer`, `rotation`).
- **Rotation:** correct per part number or package with a table. On the field board, typical offsets were `-90` degrees for SOT-23, SOT-223, MSOP/VSSOP, SOIC and LQFP, and `180` degrees for SMA/SMC diodes and some connectors. Always verify in the fab's placement preview; this project ships no rotation table.
- **Before export:** refill zones, save, run DRC on the saved fill, then rebuild a fresh Gerber zip after every copper change.
- **Payment route:** check it first — some buyers can only pay on invoice, and not every fab offers it.

## Checklist before ordering

Ordering and the first power-up: [kicad-manufacture, ordering](../../.claude/skills/kicad-manufacture/ordering.md).

Use alongside `run_pre_order_check` (thresholds below are from one field board; project tool defaults may be stricter, e.g. `check_decoupling_placement` defaults to 1.5 mm):

1. DRC with schematic parity on the saved fill, only documented exceptions left.
2. Power paths: netclass width and via count; several standard vias plus wider tracks instead of special vias or 2 oz copper.
3. Isolation and creepage measured per layer against the zone fill.
4. Decoupling capacitors at most about 2.5 mm from the pin (project check default: 1.5 mm).
5. Sense and shunt lines as pairs, checked first.
6. Ground not split: island check, and ground path from IC pins to the next via (on the field board, stitching vias were added above 8 mm).
7. Silkscreen minimums, zero silk overlap, copper to edge.
8. No empty part-number fields in the BOM.
9. CPL rotation checked in the fab's placement preview.
10. Gerber zip rebuilt after the last copper change.
