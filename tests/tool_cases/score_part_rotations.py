"""score_part_rotations: registration for the write-guard test (issue 147 contract, issue 545 tool)."""

TOOL = "score_part_rotations"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it loads the board with write_layer.load and reads raw pad and zone tokens; it saves nothing and opens no "
    "scratch copy (tests/test_part_rotation_score.py::test_the_score_never_writes)"
)
