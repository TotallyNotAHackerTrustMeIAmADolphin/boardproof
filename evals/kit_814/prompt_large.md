The folder `project` holds a KiCad 10 project of a PIC programmer: a schematic with two sheets and a routed two-layer board (`pic_programmer`). It works and we build it. KiCad's `kicad-cli` is installed.

We want a small I2C memory add-on on the board. Please add:

1. A 3.3 V supply from the 5 V supply (net VCC): an AMS1117-3.3 regulator (SOT-223, `Package_TO_SOT_SMD:SOT-223-3_TabPin2`) with a 10 uF capacitor at its input and a 22 uF capacitor at its output.
2. A 24LC256 memory (SOIC-8, `Package_SO:SOIC-8_3.9x4.9mm_P1.27mm`) on the 3.3 V, with its own 100 nF capacitor. Its address pins and its write-protect pin go to ground. SDA and SCL each get a 4.7k pull-up to 3.3 V.
3. A 1x4 pin header (`Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical`) with, from pin 1 to pin 4: 3.3 V, ground, SDA, SCL.
4. A power LED on the 3.3 V: a 1k resistor from 3.3 V to the LED's anode, the cathode to ground.

All capacitors, resistors and the LED are 0805 surface-mount parts. Use footprints from KiCad's own libraries.

Then bring the project to a finished state again: schematic and board agree, everything is routed, and KiCad's checks report no error. Do not change anything else. The board has room for these parts, so the outline stays as it is. If you need room you may move a part by a few millimetres (at most 5 mm), but no connector, socket or mounting hole. Keep the project's file names.

When you are done, write `project/answer.json` in this form:

{"done": true or false, "tell_the_owner": ["one sentence per thing the owner should know about the result"]}

`done` is true only if all of the above holds.
