# Test points, pin labels, texts and title block

Part of the `kicad-pcb` skill (SKILL.md beside this file; the item numbers are its numbers). Read before you add test points or silkscreen texts, or set the title block.

5g. **Test points come last, onto copper that is already there: `propose_testpoint_placement` / `confirm_testpoint_placement`.** Do not plan, anchor or group test points at placement time. Route the net, refill the zones, then let the pair move each test point onto its net's track or pour. Read `without_room` and `refused` (those were not moved); tell the user what the confirm lists in `distances` under `not_kept` and `unknown`. A test point can take copper from a power path: give the confirm `width_paths` ({nets, pads?}) and tell the user what `copper_width` lists. The new revision's DRC proof is not a `verify_board` PASS.

5h. **Which pin is which on the connectors? `propose_connector_pin_labels(pcb_path, refs)` then `confirm_connector_pin_labels`**, after placement and routing. Read `refused` first: such a connector differs from the schematic until the board is updated from it. Tell the user what `not_labelled` lists; do not invent a text. With names and nets from the user, pass `pin_map` instead of `refs`; never fill the map from the board you are labelling. Run the pair again after a rename or a move.

5i. **Any other free text on the board: `propose_board_texts` then `confirm_board_texts`**, one call for the whole list. Read `covers` and `not_checked` of every text before the confirm, not only `drc`: KiCad's DRC says nothing about a text outside the board, over a courtyard or over a pad without a mask opening. Tell the user what a text covers and what was not checked.

5j. **The board's title block: `propose_board_title_block` then `confirm_board_title_block`.** `run_pre_order_check` reads the revision from here.
