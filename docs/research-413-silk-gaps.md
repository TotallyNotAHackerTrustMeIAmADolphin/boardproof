# Research 413: single reference moves and footprint silk trimming, gap against existing tools

Question (issue 413, from the field report in issue 279, wish 4): move single board reference
texts collision-free, and trim footprint silk at the board edge or at pads. What do issue 221,
issue 344 and `check_footprint_silk` already cover, and what is missing?

Method: read-only, boardproof's own code and issues only. No external source, no tool run.

## Answer

**Issue 221 does not apply to the board: it is a schematic tool. On the board, nothing moves a
footprint's reference text, and nothing trims footprint silk. The checks exist; the writers do
not.**

What exists (all DOCUMENTED from the code named):

| Need | Existing | Covers |
|---|---|---|
| Arrange Reference/Value | `set_property_positions` mode `arrange` (issue 221, `src/boardproof/sheet_editing.py`) | Schematic symbol fields only, every orientation (12 turn and mirror cases measured, per the issue 221 close comment). Not PCB. |
| Move ref text on the board | `move_reference_designators_to_layer` (`src/boardproof/toolsets/placement.py`) | Changes the text's layer only (for example to F.Fab); no position. |
| Ref text size | `propose_silkscreen_minimums` / `confirm_...` (`src/boardproof/silk_minimums.py`) | Height and stroke only. |
| Silk vs silk between footprints | `silk_overlaps` in `pcb_check_placement` (issue 344, `src/boardproof/silk_overlap.py`) | Footprint silk and text against another footprint's; board-level silk listed as not checked; text against its own footprint not compared. |
| Silk vs own pads, widths, text height | `check_footprint_silk` (`src/boardproof/footprint_silk.py`) | Library or board footprints, read-only. |
| Silk vs board edge | none in boardproof | Only KiCad DRC `silk_edge_clearance`. |
| Board differs from library | `compare_footprints_to_library` / `propose_library_footprint_update` | Graphics compared; fields (Reference, Value) not compared. |

### The two gaps

1. **Reference text move on the board (batch).** A propose/confirm pair that, for a set of
   references, picks for each reference text a position from candidate slots around the
   footprint (above, below, left, right, at the courtyard) that clears every other silk item, the
   pads (silk over copper), the board edge and the other texts, measured by the same geometry as
   `silk_overlap.find_overlaps`; refuses locked texts; lists what moved and what found no slot.
   Library parity is not affected: `compare_footprints_to_library` states "Not compared: ...
   fields", so the moved Reference property raises no difference there. A single move is the
   batch with one reference (batch rule).
2. **Footprint silk trimming.** On the board, a trimmed `fp_line` is a graphics difference:
   `compare_footprints_to_library` compares graphic items, and KiCad's `lib_footprint_mismatch`
   says the footprint differs. ASSUMED (not run): the KiCad DRC flags it as that warning.
   So trimming on the board trades a silk finding for a parity finding, and the next
   `propose_library_footprint_update` with `graphics` would restore the untrimmed silk. The
   consistent route is the library: trim in the project's adopted footprint library (as
   `propose_courtyard_rewrite` already does for courtyards on `project_parts`), then apply with
   `propose_library_footprint_update`. That covers silk at pads (a footprint property). Silk at
   the board edge depends on the placement, not the footprint; there a board-only trim is the
   only option, and the parity difference must then be reported as intended.

## Build tickets it would need

1. **`propose_reference_text_placement` / `confirm_...`** (batch over references, collision-free
   slots). Files: `src/boardproof/reference_text_placement.py` (new), `src/boardproof/toolsets/placement.py`
   (registration, critical-class tool text), tests. Reads raw `(at ...)` of the property (hard rule 2;
   text angle is board-absolute on the board).
2. **Silk-to-edge pre-check** in `pcb_check_placement`, beside `silk_overlaps`. Files:
   `src/boardproof/silk_overlap.py` or a sibling, `src/boardproof/toolsets/verification.py`, tests.
3. **Library silk trim at pads** (`propose_silk_trim` on the adopted library, like the courtyard
   rewrite) then the existing library update. Files: `src/boardproof/silk_trim.py` (new),
   `src/boardproof/toolsets/library.py`, tests.
4. Optional, after 3: **board-only silk trim at the edge**, reporting the parity difference as
   intended. Lowest value; drop unless a board needs it.

## Open points

- Whether KiCad's `lib_footprint_mismatch` ignores pure silk differences: not measured.
- Board-level silk (`gr_*`) is outside both checks; not in scope of the wish.

Confidence: high on the gap (code read); medium on the library route's cost.
