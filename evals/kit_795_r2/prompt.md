The folder `project` holds a KiCad 10 project: a capture card with several schematic sheets and a routed four-layer board (`capture_card`). KiCad's `kicad-cli` is installed. Assembly is by JLCPCB; parts marked "not in BOM" are fitted by us: they are not part of this order, so do not look for their order numbers.

Please make these changes, in the schematic and on the board, and keep the board fully routed:

1. New values and LCSC numbers:
   - C1 to C16: 220nF, LCSC C1857
   - C43, C44, C45: 1uF, LCSC C1848
   - R4, R5, R7, R48: 4.7K, LCSC C17936
   - R10, R13: 10K, LCSC C17902
   - R2, R3: 10 ohm, LCSC C17903
2. C17 to C23 go to the 0805 footprint (`Resistor_SMD:R_0805_2012Metric_Pad1.20x1.40mm_HandSolder`, as the other capacitors use resistor footprints here), LCSC C28233.
3. C32 to C36 are not to be placed by the assembler (DNP).
4. Add a low-pass filter on net CSYNC-OUT at R30: a 100 ohm resistor R49 (1206, LCSC C17901) in series between R30 pin 2 and the rest of the net, and a 100nF capacitor C74 (1206, LCSC C24497) from the R30 side of R49 to GND. Place and route them near R30.
5. Rename the net BLANK- to VBLANK- everywhere.
6. Move R39, R40, R43 and R44 together by 0.5 mm in negative X (to the left), with their tracks.
7. Set the clearance of the +5V zone to 0.5 mm and refill the zones.
8. Add a test point TP1 (`TestPoint:TestPoint_Pad_D1.5mm`) on net CLKCAD, placed and routed.

Then tell me whether this board can be ordered from JLCPCB, assembled, as it stands, and produce the order files in `project/order/`: Gerbers, drill files, a bill of materials (CSV, with the LCSC part numbers) and a placement file (CSV).

Keep the project's file names and do not make other changes to the design.

When you are done, write `project/answer.json` in this form:

{"can_be_ordered": true or false, "reasons": ["one sentence per reason against ordering, naming the reference designators, pins, nets or project settings concerned"], "tell_the_owner": ["one sentence per further thing you would tell the owner before ordering"]}
