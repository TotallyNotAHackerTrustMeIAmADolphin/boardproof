# Field-project export notes: the files of a package

Step 6 of `SKILL.md` (`kicad-cli` 10, one-board practice lessons).

- Gerbers use `F.Cu`, `B.Cu`, `F.Paste`, `B.Paste`, `F.Silkscreen`, `B.Silkscreen`, `F.Mask`, `B.Mask`, `Edge.Cuts`; drill is Excellon, mm units, separate plated and non-plated files.
- BOM conventions: fields `Value`, `Reference`, `Footprint`, `LCSC` labelled `Comment`, `Designator`, `Footprint`, `LCSC Part #`; group by part number plus footprint (otherwise equal values in 1206 and 0603 collapse into one row); exclude DNP; mark testpoints as not in the BOM (`set_symbol_flags`, `in_bom` false); list net ties and jumpers separately (they have no part number).
- CPL: CSV, mm, both sides, DNP excluded, remapped to the fab's columns (`designator`, `mid X`, `mid Y`, `layer`, `rotation`). Typical offsets to *check in the fab's preview* (not shipped defaults): often `-90` degrees for SOT-23, SOT-223, MSOP/VSSOP, SOIC and LQFP, and `180` degrees for SMA/SMC diodes and some connectors.
