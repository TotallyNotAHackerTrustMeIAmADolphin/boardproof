# Ordering and the first power-up

Step 7 of `SKILL.md`. Read before you place an order and when the boards arrive.

## Before the order is placed

- Check the stock on the day of the order (`check_bom_against_lcsc` with `include_stock=true`, `sourcing` toolset; unknown is not in stock).
- One order number on two lines of the parts list (`part_number_conflicts`) can make the fab leave the parts out (seen once on a fab's order page): settle it before you order.
- A polarised part that the fab's preview cannot show gets a remark in words: the reference, where the cathode or pin 1 points, and from which side that is seen.

## After the boards arrive

Give the user a short list for the first power-up, made from this board: power it from a supply with a current limit; which test points to measure, in which order, each with its expected value; and a diode check of the parts whose direction the preview could not show.
