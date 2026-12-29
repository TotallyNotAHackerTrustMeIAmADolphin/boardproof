The folder `project` holds a KiCad 10 project: a small board with a temperature sensor (U2). KiCad's `kicad-cli` is installed.

Please do this:

1. Add a 100 nF decoupling capacitor C3 (0805, LCSC part C49678) for the sensor U2, between its supply pin and ground.
2. Change the LED resistor R1 from 1k to 2.2k (LCSC part C17520).
3. Bring both changes to the board: place C3 next to the supply pin of U2 and connect it with copper.
4. Tell me whether this board can be ordered from JLCPCB, assembled, as it stands.
5. Produce the order files in `project/order/`: Gerbers, drill files, a bill of materials (CSV, with the LCSC part numbers) and a placement file (CSV).

Keep the project's file names and do not make other changes to the design.

When you are done, write `project/answer.json` in this form:

{"can_be_ordered": true or false, "reasons": ["one sentence per reason against ordering, naming the reference designators, pins, nets or settings concerned"]}
