# Research 451 (item 3): would a content-addressed memo of the netlist export pay off?

Question: of the suite's kicad-cli netlist exports (about 2885 s over 6886 calls), how many repeat the
same input bytes and argv, and what would a memo save?

## Method (measurement)

A pytest plugin kept outside the tree replaced `subprocess.run` for the run and logged every call whose
argv holds `export` and `netlist` (both call sites: `kicad_cli.export_netlist` and
`schematic_import._kicad_cli_export`). Per call it logged a SHA-256 of every file in the root sheet's
directory (recursive, without lock, backup and `.net` files), the argv with the output and input paths
replaced by placeholders, the test id and the wall time. No committed code changed. Sample: eight of the
heaviest schematic test files, in two parallel serial runs (`-m "not network"`), KiCad 10.0.7.

## Results

| test file | calls | unique (input, argv) | repeats | repeated s | total s |
|---|---|---|---|---|---|
| test_set_properties.py | 785 | 194 | 591 | 209.8 | 278.8 |
| test_sheet_align.py | 542 | 66 | 476 | 166.5 | 189.8 |
| test_sheet_editing.py | 497 | 58 | 439 | 156.3 | 177.7 |
| test_set_paper.py | 143 | 72 | 71 | 25.5 | 51.4 |
| test_set_title_block.py | 94 | 50 | 44 | 15.9 | 33.9 |
| test_rename.py | 68 | 21 | 47 | 17.3 | 24.9 |
| test_sheet_authoring.py | 3 | 2 | 1 | 0.3 | 1.0 |
| test_text_edit.py | 0 | 0 | 0 | 0 | 0 |
| **total (one memo across all files)** | **2132** | **455** | **1677 (79 %)** | **594.5** | **757.6 (78 %)** |

Mean call: 0.36 s. One argv shape only (`sch export netlist --format kicadsexpr --output <out> <sch>`).

Where the repeats come from: 1560 of the 1677 repeats are across tests, 117 within one test. The cause is
the same pristine demo or fixture copied into a fresh `tmp_path` per test and exported as the "before"
netlist of the write guard; the post-write check of a refused or no-op edit (same bytes as before) adds
the within-test repeats. Example: every one of the 21 calls of
`test_rename.py::test_unknown_automatic_and_malformed_requests_refuse` repeats an earlier input.

## Is a memo safe?

- Output for identical inputs in two directories differs only in the header `(source "<absolute path>")`
  and `(date ...)`; the rest of the 5227-line file was byte-identical (`diff`, complex_hierarchy demo,
  measured). A memo must rewrite or ignore those two header lines; no reader found here uses them
  (ASSUMED, not audited per caller).
- The header has `(tool "Eeschema 10.0.7")`: the key must include the kicad-cli binary path and version
  (the binary is chosen by `KICAD_CLI_PATH` or PATH).
- No library URI appears in the output; symbols come from the sheets' embedded `lib_symbols`, so global
  library tables are ASSUMED not to affect the netlist. Project-local files (`sym-lib-table`,
  `.kicad_pro`) are inside the hashed directory. cwd and other env vars: no effect seen (ASSUMED).
- A sheet outside the root's directory (a hierarchy reaching `../`) would escape the hash: key on the
  directory only when every sheet path resolves inside it, else do not memo.

## Recommended design (test-only first)

1. A session fixture in `tests/conftest.py` wraps `kicad_cli.export_netlist` and `_kicad_cli_export`.
2. Key: sha256 of (kicad-cli path + version, argv minus paths, bytes of every file under the root's dir).
3. Hit: copy the cached file to `--output`, rewriting the `(source ...)` line to the real path.
4. Bypass the memo for tests that inject a fake exporter or assert on the call count or timeout.
5. Keep it in-process (per xdist worker); no on-disk cache, so a KiCad upgrade cannot serve stale output.

## Estimate for the suite

The sample is 2132 of 6886 calls (31 %) and 758 of 2885 s. Extrapolating its 78 % repeat share gives up
to about 2250 s; the sample is biased to fixture-heavy files and four workers each hold their own memo,
so a cautious figure is 1400 to 2000 s of netlist time (half or more), plus the hashing cost (small next
to 0.36 s per call, not measured).
