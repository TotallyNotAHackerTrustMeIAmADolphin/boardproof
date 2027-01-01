---
name: kicad-schematic
description: Use when building, wiring, or editing a KiCad schematic -- e.g. "draw the schematic", "add a symbol/component to the schematic", "wire these pins", "connect VCC to the MCU", "add a power flag or net label", "assign footprints", "fix the annotation", "why does ERC say this pin is unconnected". Wraps this project's own `schematic` MCP toolset (`list_toolsets` shows it, `load_toolset` loads it, and the server then lists every one of its tools by name; this description does not repeat that list).
---

# Schematic construction workflow

## The goal: a schematic a person can follow by eye

A right netlist and a clean ERC are not enough. Done means:

- Real wires inside a block. Labels only between blocks and for supplies, never a stub and a label on every pin.
- Signal flow left to right, supply on top, ground at the bottom.
- Each block drawn like the data sheet's application circuit; capacitors at the pins they serve.
- Repeated blocks drawn alike.
- A4 sheets, one block group each, not one large sheet *(owner)*. Nothing overlaps.
- Notes: at most three short lines; reasons go into the documents *(owner)*.

Work block by block: draw one block, `render_region` just that block (`diagnostics` toolset), open the picture and look, fix, then the next block. One picture of the whole sheet shows nothing on a large page (an A1 sheet in one picture is unreadable). Last step before "done": `check_schematic_readability` (item 5); the `readability` block of `sch_run_erc` and `check_connectivity` is a warning from it, not a pass.

`set_properties` is there from the start. Every other `schematic` tool needs `load_toolset`, which takes a list of names to load several at once. A loaded set's tools are listed with your next step at the earliest: make one more call, then search by name; if that still finds nothing, say so to the owner. Write no client of your own and keep no saved tool list.

## Files beside this one

- `building.md`: read before you place or wire many parts (specs, batches, snap, `connect_pins`).
- `checking.md`: read before you call a schematic checked, and when a report answers `incomplete`.
- `editing.md`: read before you delete, move, turn, arrange or replace a block on a sheet.
- `sheets.md`: read before you touch a sheet that another sheet uses, or a sheet symbol.
- `symbols.md`: read before you change a placed symbol's library symbol, fields, flags or names.

1. **The walk from a fetched part to a wired symbol: one tool per step, in this order.** Steps a and b belong to the `library` toolset (the kicad-sourcing skill has the details); the rest is this toolset.
   - a. `propose_adopt_parts` once with every part of the batch: the datasheet is mandatory (a symbol that has none needs `datasheet` in its part, else that part and with it the whole call is rejected).
   - b. `confirm_adopt_parts` with the token: it writes a NEW revision folder (`<project folder>_adopted` beside the source unless `output_dir` was given to `propose_adopt_parts`), leaves the source untouched and returns the revision's board as `pcb_path`. The revision holds a copy of the project with its schematic, so every later call uses the schematic in that folder, never the source.
   - c. `add_symbols` with the adopted `lib_id` (`project_parts:<symbol name>` unless `library_name` was set): a placed symbol takes over the Footprint, Datasheet and LCSC of its library symbol (item 2), so an adopted part arrives with its Footprint. A placed symbol has an empty Footprint only when its library symbol has none (`Device:R` has none): that stays empty until `assign_footprints`.
   - d. `check_symbol_fields` lists the placed symbols whose Footprint, LCSC or Datasheet is missing or empty; `get_properties` reads the values.
   - e. `assign_footprints` with one `{reference: footprint_id}` mapping for every symbol that still has no Footprint (`set_properties` for the other fields).
   - f. `get_symbol_pins`, then `connect_pins` (item 13). A turn by 180 degrees reverses the pin order: for `Device:R` pin 1 is the top pin at rotation 0 and the bottom pin at rotation 180. The side of a pin inside the symbol's drawing is a property of the library symbol, so only rotation and mirror of the instance change it (`rotation` and `mirror` of `add_symbols`, later `rotate_items` and `mirror_items`, item 10); look at `get_symbol_pins` before you wire.
   - g. `add_no_connects` marks the pins that stay open, found from the netlist (`add_labels` with kind `no_connect` puts one marker at a point you give).
   - h. `sch_run_erc` (`verification` toolset); for a hierarchical project `check_project`; `diff_schematic` compares symbols and nets with an earlier state (another path or a git revision).

   `add_symbols`, `add_wires`, `add_labels`, `connect_pins`, `rotate_items`, `mirror_items`, `replace_symbols` and `add_no_connects` take `dry_run`: use it first when the result is not obvious; the first four also return `nets`, the net change they would make; `add_symbols`, `add_wires`, `add_labels` and `add_junctions` name in `compared` the sheets their comparison read, and unless it names a project netlist, a join through any other sheet (a parent's global label or sheet pin) is not seen. A placeholder placed early becomes the adopted part with `replace_symbols` and `library_fields: true` (item 15; without that option the symbol keeps its own Footprint text), a note beside a part is `add_text`, and `rename_ref` and `rename_net` (item 18) change names without relabelling by hand.

2. **Build in batches.** `add_symbols`, `add_wires`, `add_junctions`, `add_labels` and `assign_footprints` take a list and do the whole set in one call: never loop them one item at a time. A placed symbol takes over the fields of its library symbol. Send edits that depend on each other one after another (`building.md`).

3. **Be deliberate about `snap`, this one fails silently.** Grid snapping in the underlying library can move a wire end or power flag off an off-grid pin with no error, so the connection never exists. `add_wires` and `add_labels` land a point within 0.01 mm of a pin, label, junction, sheet pin or wire end exactly on it and round every other point to 1.27 mm (`"snap": false` moves nothing). Better, do not type pin coordinates: wire by pin with `connect_pins` (item 13).

4. **Render it and actually look at it** (`render_schematic_diagnostic` or `render_region`, `diagnostics` toolset) before declaring a schematic done. A render is `authoritative: false` and ERC is not a readability check. What you changed in symbols and nets: `diff_schematic`, not your own script.

5. **Run `check_schematic_readability` last**, on every schematic you touched. `passed: false` or a warning means not done: fix it; `incomplete` means part of the sheet was not judged (`checking.md`).

6. **Check connectivity, then run the authoritative ERC.** `check_connectivity` right after wiring; then `sch_run_erc` (`verification` toolset), or `check_project` for a hierarchy; `check_symbol_fields` for empty Footprint, LCSC and Datasheet, which neither reports; `find_overlaps` (item 11). `incomplete` and `no_gaps` are not verdicts. To prove the connections you meant exist, read an exported netlist (`diff_schematic` shows what changed). A net above a few volts: compare its voltage with the limit of every pin on it with `check_net_voltage_limits` before the layout, taking each limit from a datasheet you read, never from memory, and never raising one to get rid of a finding (`unknown` stays open).

7. **Hierarchical (multi-sheet) projects: the tools that place symbols are guarded.** They attach the sheet's instance data or refuse with `unproven_instance_data`, writing nothing. Read `instance_data` in the result. Build sub-sheets with `create_sheets` and `add_sheet_symbols` (`sheets.md`).

8. **Never hand-edit the `.kicad_sch`.** Even for a "small fix": never patch `.kicad_sch`, `.kicad_pcb`, `.kicad_sym`, `.kicad_mod`, `.kicad_pro` or `.kicad_dru` with Read/Write/Edit/sed or any raw text. When deriving a PCB from the schematic, make sure `kicad-cli` is resolvable first (`ensure_kicad_cli_on_path()`): `kicad_tools.schema.PCB.from_schematic()` silently falls back to a pure-Python netlist extractor that once merged a chip's VCC and GND pins onto one net.

9. **Rework a sheet in place; do not reset it.** `delete_symbols`, `delete_wires`, `delete_labels`, `delete_junctions`, `move_symbols`, `move_labels`, `set_property_positions`, `set_text`, `add_text` (never a label for a note), `set_paper`, `move_text`, `delete_text`. A refused `connectivity_changed` means a net would change: pass `allow_connectivity_change` only when that is the intent, and read the listed changes. To move nets to other pins of one part use `move_nets_to_pins`, every net of a swap in one call, then check the datasheet (`editing.md`).

10. **Turn or mirror placed symbols with `rotate_items` and `mirror_items`**, never by editing the angle (`editing.md`).

11. **Look for overlaps with `find_overlaps`, for off-grid points with `sch_run_erc`.** An empty result is no proof; a cut list is not the whole (`checking.md`). Fix labels on pins with `propose_label_stubs` and `confirm_label_stubs`, never label by label.

12. **Repeat a circuit with `replicate_group`; move a block with `propose_move_region`** then `confirm_move_region` (`editing.md`).

13. **Wire by pin, not by hand-computed offsets.** `get_symbol_pins` gives the points; `connect_pins` wires a list of `{from, to}` pairs. A label never sits directly on a pin: give `add_labels` the pin's point and it draws the stub. Symbol bodies are not checked: render the sheet (`building.md`).

14. **Change the pins of an existing sheet symbol** with `add_sheet_pins`, `remove_sheet_pins`, `move_sheet_pins`, `sync_sheet_pins` (`sheets.md`).

15. **Replace a placed symbol by another library symbol** with `replace_symbols`: check each pin pair's function yourself, and correct every field in `fields_kept`, or the wrong part is ordered (`symbols.md`; on a routed board, `kicad-pcb` step 1b).

16. **Bring the embedded library symbols up to date** with `refresh_lib_symbols` (`symbols.md`).

17. **Mark open pins with a no-connect, by pin**, with `add_no_connects` (`symbols.md`).

18. **Rename a net or a reference** with `rename_net` and `rename_ref`, never by editing labels one by one (`symbols.md`).

19. **Put fields on placed symbols with `set_properties`** (LCSC, MPN, Value, Footprint); it is there from the start (`symbols.md`). The schematic is the source: `Manufacturer`, `MPN`, `LCSC`, `Datasheet`, `Footprint` and the footprint's 3D model fit the ordered part; lists are derived from them. After a part exchange, `remove` the old one's leftover fields.

20. **Set the real flags `in_bom`, `dnp`, `on_board`, `in_pos_files`** with `set_symbol_flags`, never with a field (`symbols.md`).

21. **Set title blocks** with `set_title_block`, batch over sheets (`symbols.md`).

22. **Check the house style** with `check_schematic_style` before you hand a schematic over (`checking.md`).

23. **Field notes** (STM32 FDCAN HSE crystal, load capacitors, part rationale): [docs/wiki/schematic.md](https://github.com/TotallyNotAHackerTrustMeIAmADolphin/boardproof/blob/main/docs/wiki/schematic.md). Verify crystal $C_L$ and MCU limits from datasheets, not library names.

24. **Read `net_class_changes` after every edit**: a net that leaves its class loses that class's clearance. `net_classes_checked: false` means not compared, not unchanged (`symbols.md`).
