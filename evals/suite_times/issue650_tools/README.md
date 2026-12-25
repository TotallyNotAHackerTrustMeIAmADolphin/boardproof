# Working files of issue 650 (remove this folder before the landing)

Scripts of the session that measured and cut the suite, for the session that goes on. `SCRATCH` and `CHECKOUT` in them stand for the scratch folder and the checkout: replace both first (`sed`). They are not reviewed. The Python files end in `.py.txt` so that lint skips them: rename them back in the scratch folder. A few parameter strings in the times table are replaced by `[param-withheld-N]`.

- `times_by_test.tsv`: newest measured seconds per test. `parts/`: file lists of the measured parts; `part.sh NAME paths` runs one, `step.sh NN` also sums it and prints new comments, `chunks.py` plans parts, `sum.py` and `tot2.py` add up.
- `putall.py LIST`: put functions (`file::name` per line) back as on `main`; then `undef.py` (helpers and imports), `fix.py` (missing fixtures), `rat2.py` (ratchets.toml from `main`), `cmp.py` (bodies that differ from `main`). `recut.py`: apply the cut again to a file taken from `main` in a merge; set its base sha. `deadchg.py`: changes of `main` the tree lacks. `droplist.py`: writes `../issue650_dropped_tests.txt`.
- `undef.py` can put an import into a docstring that has a line starting with "from": check docstrings after it.
- Probes: `instr.py` (log each refusal of a self-check), `instr_m.py`, `mutplug.py`, `rounds.py`, `rounds2.py` (switch each off alone). `sites.txt`, `fired.tsv`, `never.txt`, `mut_results.tsv`: their data on `6e922cde`. `probe_times.tsv` (needed by several) is in commit `d174a9d1`, folder `evals/suite_times/ticket-650/`.
