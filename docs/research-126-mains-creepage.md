# Issue 126 follow-up: can KiCad's creepage check be scoped to a net class?

This note adds to `docs/research-mains-clearance-creepage.md` (the main answer to issue 126). It does not
repeat it. Tags: VERIFIED (read in source or fetched and quoted), DOCUMENTED (publisher page read),
ASSUMED.

## 1. Answer in short

1. **Standards' values.** No change from `docs/research-mains-clearance-creepage.md` section 3: the table
   map (IEC 60664-1, IEC 62368-1, IEC 61010-1) is DOCUMENTED from publisher previews; no millimetre figure
   could be read from a public primary source, so every figure for 230 V stays ASSUMED and must come from
   the user's licensed copy. This note adds no table value.
2. **The stated limit "the creepage check cannot be scoped to a net class (KiCad 10.0.7)" is wrong as
   worded.** What is true: a net class has no creepage field, so creepage cannot be set in the net-class
   table of the project file. What is false: a creepage rule in a `.kicad_dru` can be scoped to net
   classes with a condition, and KiCad 10.0.7 applied such rules in a measurement (VERIFIED, main note
   section 4.2: `A.NetClass == 'Mains' && B.NetClass != 'Mains'` reported 22 pairs).
3. **Tool consequence:** a boardproof tool must write creepage as `.kicad_dru` rules with net-class
   conditions, never expect it in the net class itself, and treat "mains net classes present, no creepage
   rule" as INCOMPLETE (KiCad then skips the test silently, section 2).

## 2. Source evidence

Source read: the KiCad source checkout in `.tools/kicad-src` (master, commit 261e1b1 of 2026-12-06, not
the 10.0.7 tag; the main note compared the creepage provider at tag 10.0.7 with the 10.0 branch and found
it identical). VERIFIED by reading:

- `include/netclass.h`: the class holds `std::optional<int> m_Clearance` with `GetClearance`/`SetClearance`;
  a search for "creepage" in `include/netclass.h` and `common/netclass.cpp` finds nothing. So a net class
  carries clearance but no creepage.
- `pcbnew/drc/drc_rule_parser.cpp` line 555: `case T_creepage: c.m_Type = CREEPAGE_CONSTRAINT;` so
  creepage exists only as a custom-rule constraint.
- `pcbnew/drc/drc_test_provider_creepage.cpp`:
  - `if( !m_drcEngine->HasRulesForConstraintType( CREEPAGE_CONSTRAINT ) ) { REPORT_AUX( wxT( "No creepage
    constraints found. Tests not run." ) ); return true; }` The test is skipped with only an aux report
    line when no rule exists; it is not an error and not a violation. This is the fail-open trap a tool
    must close.
  - `placeholderConstraint( aNetCodeA, aNetCodeB, aLayer )` builds two `PCB_TRACK` items carrying the two
    net codes and calls `EvalRules( CREEPAGE_CONSTRAINT, &bci1, &bci2, aLayer )`. Rules are therefore
    evaluated per net pair and layer, so conditions on `NetClass` or `NetName` resolve. A condition that
    depends on position (`intersectsArea`) does not resolve on these placeholders (main note 4.1).
  - `HasConditionalConstraint( CREEPAGE_CONSTRAINT )` (line 291) selects a per-item evaluation path when
    rules have conditions.

## 3. What a boardproof tool should do

- Input: net classes and their net patterns, pairs with `creepage_mm` and `clearance_mm`, plus the
  standard, edition and table the user names. Values come from the user; the product embeds no table.
- Write: net classes (with clearance) into the project file; one creepage rule (and a pair clearance rule
  where it differs) per class pair into the `.kicad_dru`, through the project write layer (hard rule 1).
- Check: run `kicad-cli pcb drc`; if the report lacks the creepage phase, or mains classes exist with no
  creepage rule, the result is INCOMPLETE, never PASS.
- Report: the measured distances against the user's figures, labelled "unreviewed". No output may say a
  mains value is verified or compliant; that needs a human safety review, recorded outside the tool.
- Not checkable by KiCad (main note section 5): distances through air across bodies, between layers,
  inside parts, coating credit, material group, pollution degree, altitude. The tool lists these as
  unchecked in every report.

## 4. Open points

- The 10.0.7 tag itself was not re-read here (the checkout is master); the main note's 10.0.7 measurement
  covers behaviour.
- Standards' millimetre figures remain ASSUMED. No new source fetch was made for this note.
- No instructions were found in fetched or read material.

## 5. Sources

- `docs/research-mains-clearance-creepage.md` (sections 3, 4, 5, 8).
- KiCad source: `include/netclass.h`, `common/netclass.cpp`, `pcbnew/drc/drc_rule_parser.cpp`,
  `pcbnew/drc/drc_test_provider_creepage.cpp`, `pcbnew/drc/drc_engine.cpp` (GPLv3; read only, no code
  taken).
