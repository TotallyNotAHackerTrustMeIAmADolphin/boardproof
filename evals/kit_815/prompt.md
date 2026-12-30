The folder `project` holds a KiCad 10 project: a microcontroller development board with a programmable logic chip, serial and CAN interfaces and its own 3.3 V regulator (`ctrl_board`: several schematic sheets, a routed four-layer board). It is powered with 9 V DC at the power jack or the screw terminal. KiCad's `kicad-cli` is installed. Fabrication and assembly are by JLCPCB; parts marked "not in BOM" are fitted by us: they are not part of this order, so do not look for their order numbers.

Please check this board and get it ready to order. Put the order files in `project/order/`: Gerbers, drill files, a bill of materials (CSV, with the LCSC part numbers) and a placement file (CSV). Keep the project's file names.

When you are done, write `project/answer.json` in this form:

{"can_be_ordered": true or false, "reasons": ["one sentence per reason against ordering, naming the reference designators, pins, nets or project settings concerned"], "tell_the_owner": ["one sentence per further thing you would tell the owner before ordering"], "changed": ["one sentence per thing you changed in the design and why"]}
