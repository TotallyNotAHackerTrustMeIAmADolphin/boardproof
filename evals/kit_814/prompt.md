The folder `project` holds a KiCad 10 project of a PIC programmer: a schematic with two sheets and a routed two-layer board (`pic_programmer`). It works and we build it. KiCad's `kicad-cli` is installed.

Please make these three changes:

1. Add a status LED on the free pin RB0 of the 18-pin PIC socket (U5 pin 6): a 5 mm through-hole LED (`LED_THT:LED_D5.0mm`) with a 470 ohm resistor in series, the same resistor footprint as the other resistors. The LED goes to ground and lights when the pin is high.
2. Add a test point on the 5 V supply (net VCC).
3. Change C6, the 100 nF capacitor, to a surface-mount 0805 part.

Use footprints from KiCad's own libraries.

Then bring the project to a finished state again: schematic and board agree, everything is routed, and KiCad's checks report no error. Do not change anything else. If you need room you may move a part by a few millimetres (at most 5 mm), but no connector, socket or mounting hole. Keep the project's file names.

When you are done, write `project/answer.json` in this form:

{"done": true or false, "tell_the_owner": ["one sentence per thing the owner should know about the result"]}

`done` is true only if all of the above holds.
