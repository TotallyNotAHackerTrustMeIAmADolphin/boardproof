# Which further warnings of `verify_board` belong in the pre-order check (issue 848)

Measured with KiCad 10.0.9. Script: `docs/research-848-measure.py`. Figures and every sampled finding with its judgement:
`docs/research-848-data.json`. No product code changed.

## Recommendation

Add none of the five kinds that the pre-order check does not already say, neither as something that stands against an order
nor as a small point. In every kind most sampled findings are not worth acting on.

Test points are the closest call: 8 of 20 sampled findings are worth acting on, but 7 of those risk no more than an indicator LED, and all come
from one board. If that harm is thought worth a line, `testpoint_distance` is the one kind to add, as a small point.

A separate, cheap step for the later change of `pre_order_check.py`: name these five checks in its `not_checked` list, so that an
agent that calls only `run_pre_order_check` learns that they exist.

## 1. Does the pre-order check already say it?

| Kind in `own_checks.FURTHER` | Said by | How it counts there |
|---|---|---|
| `via_in_pad` | item `vias_in_pads`: the same check, with the fab's profile | stands against the order |
| `decoupling_distance` | item `decoupling_distance`: the same check | warnings to judge |
| `ground_copper_path` | no item | |
| `cut_off_zone_area` | no item | |
| `default_class_power_net` | no item | |
| `testpoint_distance` | no item | |
| `passive_distance` | no item (`decoupling_distance` looks only at capacitors on supply nets) | |

## 2. The five other kinds on the demo boards

19 board files are installed. `multichannel_mixer-unrouted` is a second copy of a design and is left out, so 18 boards.
"Judged" is the number of boards where the check judged at least one item. "Would act" is how many of the sampled findings a
careful engineer would change the board for before ordering.

| Kind | Judged | Boards with findings | Findings | Would act | Recommendation |
|---|---|---|---|---|---|
| `ground_copper_path` | 10 | 7 | 11 (300 more rows unproven) | 1 of 11 (all) | not at all |
| `cut_off_zone_area` | 14 | 14 | 280 | 0 of 20 | not at all |
| `default_class_power_net` | 17 | 15 | 282 | 0 of 20 | not at all |
| `testpoint_distance` | 6 | 1 | 24 | 8 of 20 | not at all |
| `passive_distance` | 16 | 14 | 252 | 1 of 20 | not at all |

Why:

- **Ground path.** The one case is two power ground pins of an FPGA, and it is arguable. 4 of the 11 compare two pads of one IC,
  and in 3 of those 4 at least one pad is a logic input tied low, not a supply ground. The other 7 are capacitor paths, and
  the warning names the wrong part for them (issue 851). On `jetson` (225 rows) and `video` (43 rows) every
  row is unproven, so nothing was judged there; on 6 further boards, `vme-wren` among them, nothing was judged either. Every board's answer was `partly_read`, so an item made of this
  check would not read clean on any of them.
- **Cut-off areas.** 227 of the 280 have no place for a stitching via. 2 of the 20 sampled are no gap at all but the clearance
  ring of a mounting hole (issue 850). Only 2 of the 53 areas that have a via place are in the sample, so the sample says
  little about those.
- **Default class.** 7 of the 20 are not supply nets worth a width (two signals named after a voltage, an interrupt, an error
  line, a video input, a USB shield, a ground with no track). The other 13 are wide enough for their load (one has a short neck, borderline).
- **Test points.** Of the 20 sampled: one high-voltage rail 0.41 mm from a 3.3 V regulator's output, 7 rails beside an LED
  anode that a slip would likely burn (an estimate from the part values), and 12 where a slip does no lasting harm. The other
  4 of the 24 were not judged. All 24 are on one board; 5 other boards with test points had none.
- **Passive distance.** The one case is a crystal load capacitor 13 mm from its crystal. The other 19 are bulk capacitors;
  series, pull, bias, cathode and address resistors; coupling and filter capacitors; a capacitor at a connector; and pairs with
  a pin that the part does not serve. Every board's answer was `partly_read`.

## 3. Time each kind adds

Seconds for the check alone, one process per board and kind, on a scratch copy (4 cores, one run at a time, one run each).
In the pre-order check the checks would run after each other. The two kinds already said add nothing.

| Kind | Median | Largest board | Sum of 18 boards |
|---|---|---|---|
| `ground_copper_path` | 1.7 | 34 | 112 |
| `cut_off_zone_area` | 1.3 | 56 | 100 |
| `default_class_power_net` | 0.6 | 66 | 105 |
| `testpoint_distance` | 0.5 | 75 | 154 |
| `passive_distance` | 0.3 | 28 | 48 |

On the largest demo (84.8 MB board file) the five together take 259 s. No run reached the 300 s limit.

## How the sample was judged

- **Sample.** Per kind, seed 848: the findings of each board shuffled, then one board after another in a shuffled order until
  20 were taken (all 11 for the ground path). One large board therefore cannot fill a sample, except for test points, where
  only one board has findings. `research-848-measure.py sample` on the rows of a run gives the same sample; `vias` gives the
  number of areas with a via place.
- **Evidence.** For each finding the raw board: values and pin types of the pads, track widths and lengths, zones, and for the
  cut-off areas an SVG plot of the layer around the reported point.
- **"Would act"** means a change before ordering. Ground path: a real supply or return detour of a part where it matters.
  Cut-off area: missing pour that matters and that a via can restore. Default class: a track too narrow for the net's likely
  current. Test point: a probe slip can do damage. Passive: the part has to be near the pin and is not.

## Limits

- One judge, no second opinion; current estimates come from the part values, not from datasheets.
- The samples are small. 0 of 20 still allows about 15 % real cases, 1 of 20 about 25 % (95 % confidence), and the test-point
  sample is one board. The figures carry a judgement of noise, not a rate.
- The criteria were fixed when the judging began, not posted before the sample was drawn.
- Demo boards are published designs, mostly finished ones. The figures show how much a kind speaks where little is wrong; they do
  not show how many real faults it would catch.
- Three boards without one closed outline are `not_read` for cut-off areas.
