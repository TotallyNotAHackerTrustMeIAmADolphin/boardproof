# Schematic

Toolset: `schematic`. Skill: [kicad-schematic](../../.claude/skills/kicad-schematic/SKILL.md).
ERC runs through `sch_run_erc` in the `verification` toolset. Hierarchy and symbol facts are in the
[docs/known-facts/schematic.md](../known-facts/schematic.md).

## HSE crystal and load capacitors (field-project lesson)

Practice lessons from one field board, not vendor documentation. Values marked **ASSUMED** are not measured.

- **Why an HSE crystal on an STM32 with FDCAN:** it is there for CAN bit timing, not for the ADC. The internal RC oscillator (HSI, about 1 %; check the datasheet per part) uses up much of the CAN oscillator tolerance budget on long buses or with many nodes. 16 MHz divides cleanly to 500 kbit/s and 1 Mbit/s.
- **Load capacitors:**
  $$C_L = \frac{C_1 \cdot C_2}{C_1 + C_2} + C_{\text{stray}}$$
  where $C_{\text{stray}}$ is often 2 to 5 pF (**ASSUMED**).
- **Start-up margin:**
  $$g_{m,\text{crit}} = 4 \cdot \text{ESR} \cdot (2\pi f)^2 \cdot (C_0 + C_L)^2$$
  compared with the MCU's maximum (example from STM32G431 datasheet: $G_{m,\text{critmax}} = 1.5\text{ mA/V}$).
- **Read the crystal's own datasheet for $C_L$:** on the field board, 9 pF came only from the library name.
- **Example parts from the field board:** crystal LCSC `C13738` (3225, 16 MHz, Basic), two 10 pF load capacitors LCSC `C1634` (0603, C0G, Basic).
- **Follow-up ideas (not yet built):** a read-only crystal check (reading $C_L$ from BOM fields/datasheet, computing load caps with stray, checking $g_{m,\text{crit}}$ against the MCU limit), and a rationale field on every part recording why it was chosen.
