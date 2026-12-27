"""Tests for staged Freerouting autorouter tool (issue 525).

Freerouting 2.5.0 jar is not committed and may be absent in CI/dev VMs, so all
router-invocation tests use synthetic boards (copied from ``tests/fixtures/simple_led``)
and explicit subprocess/adapter stubs. No live Freerouting run is claimed here.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from boardproof import checkpoint, freerouting_staged as fs
from boardproof.toolsets import routing as routing_toolset

FIXTURE_DIR = Path(__file__).parent / "fixtures"
SIMPLE_PCB = FIXTURE_DIR / "simple_led.kicad_pcb"
SIMPLE_PRO = FIXTURE_DIR / "simple_led.kicad_pro"

SAMPLE_DSN = """(pcb board.dsn
  (structure
    (layer F.Cu (type signal))
    (layer B.Cu (type signal))
  )
  (network
    (net VCC (pins R1-1 U1-1))
    (net SIG_A (pins R1-2 U1-2))
    (net SIG_B (pins R2-1 U1-3))
    (net GND (pins R2-2 U1-4))
    (class kicad_default SIG_A SIG_B
      (circuit (use_via Via))
      (rule (width 200) (clearance 200))
    )
    (class Power VCC GND
      (circuit (use_via Via_PWR))
      (rule (width 500) (clearance 250))
    )
  )
  (wiring
    (wire (path F.Cu 200 0 0 100 0) (net GND) (type fix))
  )
)
"""


def _make_synthetic_project(tmp_path: Path, name: str = "board") -> Path:
    proj = tmp_path / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    pcb = proj / f"{name}.kicad_pcb"
    pro = proj / f"{name}.kicad_pro"
    shutil.copy(SIMPLE_PCB, pcb)
    shutil.copy(SIMPLE_PRO, pro)
    return pcb


# ---------------------------------------------------------------------------
# Pinned SHA-256 verification & jar lookup
# ---------------------------------------------------------------------------


def test_verify_freerouting_jar_accepts_matching_sha256(tmp_path: Path) -> None:
    jar = tmp_path / "freerouting-2.5.0.jar"
    data = b"verified-jar-bytes"
    jar.write_bytes(data)
    want = hashlib.sha256(data).hexdigest()

    got = routing_toolset.verify_freerouting_jar(jar, expected_sha256=want)
    assert got == want


def test_verify_freerouting_jar_refuses_wrong_sha256(tmp_path: Path) -> None:
    jar = tmp_path / "freerouting-2.5.0.jar"
    jar.write_bytes(b"tampered-bytes")

    with pytest.raises(routing_toolset.FreeroutingError, match="SHA-256 mismatch"):
        routing_toolset.verify_freerouting_jar(jar, expected_sha256="0" * 64)


def test_verify_freerouting_jar_refuses_missing_file(tmp_path: Path) -> None:
    with pytest.raises(routing_toolset.FreeroutingError, match="not found"):
        routing_toolset.verify_freerouting_jar(tmp_path / "missing.jar")


def test_find_and_verify_refuses_bad_env_jar_without_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pcb = _make_synthetic_project(tmp_path)
    bad_jar = tmp_path / "bad.jar"
    bad_jar.write_bytes(b"not-the-pinned-jar")

    # Even if a valid jar exists under <project>/.tools, bad FREEROUTING_JAR_PATH must refuse.
    good_dir = pcb.parent / ".tools" / f"freerouting-{routing_toolset.PINNED_FREEROUTING_VERSION}"
    good_dir.mkdir(parents=True)
    good_jar = good_dir / f"freerouting-{routing_toolset.PINNED_FREEROUTING_VERSION}.jar"
    good_jar.write_bytes(b"good-bytes")
    good_sha = hashlib.sha256(b"good-bytes").hexdigest()

    monkeypatch.setenv("FREEROUTING_JAR_PATH", str(bad_jar))
    with pytest.raises(routing_toolset.FreeroutingError, match="SHA-256 mismatch"):
        fs.find_and_verify_freerouting_jar(pcb, expected_sha256=good_sha)


def test_find_and_verify_uses_project_tools_when_env_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pcb = _make_synthetic_project(tmp_path)
    monkeypatch.delenv("FREEROUTING_JAR_PATH", raising=False)
    jar_dir = pcb.parent / ".tools" / f"freerouting-{routing_toolset.PINNED_FREEROUTING_VERSION}"
    jar_dir.mkdir(parents=True)
    jar = jar_dir / f"freerouting-{routing_toolset.PINNED_FREEROUTING_VERSION}.jar"
    data = b"pinned-release-bytes"
    jar.write_bytes(data)
    want = hashlib.sha256(data).hexdigest()

    found_jar, found_sha = fs.find_and_verify_freerouting_jar(pcb, expected_sha256=want)
    assert found_jar == jar
    assert found_sha == want


# ---------------------------------------------------------------------------
# DSN rule warnings
# ---------------------------------------------------------------------------


def test_dsn_rule_warnings_flags_dru_custom_non_default_and_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pcb = _make_synthetic_project(tmp_path)
    monkeypatch.setattr(
        routing_toolset,
        "custom_rules_not_seen",
        lambda _p: [{"name": "Creepage_Mains", "condition": "A.NetClass == 'HV'"}],
    )
    monkeypatch.setattr(
        routing_toolset,
        "managed_pair_clearances",
        lambda _p: ({("HV", "LowVolt"): 3.0}, []),
    )
    pro_payload = {
        "net_settings": {
            "classes": [
                {"name": "Default", "clearance": 0.2},
                {"name": "Power", "clearance": 0.2},
                {"name": "HV_Mains", "clearance": 2.5},
            ]
        }
    }
    orig_read_text = Path.read_text
    pro_path = pcb.with_suffix(".kicad_pro")
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda self, *a, **kw: json.dumps(pro_payload) if self == pro_path else orig_read_text(self, *a, **kw),
    )

    warnings = fs.dsn_rule_warnings(pcb)
    kinds = {w["kind"] for w in warnings}
    assert "kicad_dru_custom_rules" in kinds
    assert "kicad_dru_pair_clearances" in kinds
    assert "non_default_netclass" in kinds
    assert "isolation_class" in kinds
    pair = next(w for w in warnings if w["kind"] == "kicad_dru_pair_clearances")
    assert "HV<->LowVolt" in pair["items"]
    iso = next(w for w in warnings if w["kind"] == "isolation_class")
    assert "HV_Mains" in iso["items"]


def test_dsn_rule_warnings_flags_missing_project_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _make_synthetic_project(tmp_path)
    pcb.with_suffix(".kicad_pro").unlink()
    monkeypatch.setattr(routing_toolset, "custom_rules_not_seen", lambda _p: [])
    monkeypatch.setattr(routing_toolset, "managed_pair_clearances", lambda _p: ([], []))

    warnings = fs.dsn_rule_warnings(pcb)
    assert any(w["kind"] == "project_file_missing" for w in warnings)


# ---------------------------------------------------------------------------
# DSN net subset filtering
# ---------------------------------------------------------------------------


def test_filter_dsn_nets_keeps_targets_and_wired_obstacles_only() -> None:
    filtered, report = fs.filter_dsn_nets(SAMPLE_DSN, ["SIG_A"])
    assert report["nets_kept"] == ["GND", "SIG_A"]
    assert report["nets_fixed"] == ["GND"]
    assert sorted(report["nets_removed"]) == ["SIG_B", "VCC"]
    assert "(net SIG_A" in filtered
    assert "(net GND" in filtered
    assert "(net SIG_B" not in filtered
    assert "(net VCC" not in filtered
    # Class lists only surviving nets and drops empty classes.
    assert "(class kicad_default SIG_A" in filtered
    assert "SIG_B" not in filtered
    assert "(wiring" in filtered
    assert "(type fix)" in filtered
    # Output must re-parse cleanly as balanced S-expression.
    fs._parse_dsn(filtered)


# ---------------------------------------------------------------------------
# Plateau hint from raw S-expression pad coordinates
# ---------------------------------------------------------------------------


def test_compute_plateau_hint_uses_raw_pad_positions(tmp_path: Path) -> None:
    pcb = _make_synthetic_project(tmp_path)
    hint = fs.compute_plateau_hint(pcb, open_by_net={"LED_ANODE": 3, "VCC": 1})
    assert hint is not None
    assert hint["bottleneck_net"] == "LED_ANODE"
    assert hint["bottleneck_open_count"] == 3
    area = hint["cluster_area_mm"]
    assert area["pad_count"] >= 1
    assert area["refs"]
    assert "LED_ANODE" in hint["hint"]


# ---------------------------------------------------------------------------
# Staged propose + confirm (checkpoint, drift guard, lock guard, self-check)
# ---------------------------------------------------------------------------


def _stub_pipeline(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    open_sequence: list[int],
    run_calls: list[dict[str, Any]],
) -> None:
    fake_java = tmp_path / "java"
    fake_java.write_text("#!/bin/sh\n")
    fake_jar = tmp_path / "freerouting-2.5.0.jar"
    fake_jar.write_bytes(b"fake-jar-bytes")
    fake_sha = hashlib.sha256(b"fake-jar-bytes").hexdigest()

    monkeypatch.setenv("FREEROUTING_JAR_PATH", str(fake_jar))
    monkeypatch.setattr(routing_toolset, "find_java", lambda _p=None: fake_java)
    monkeypatch.setattr(routing_toolset, "java_report", lambda j: {"path": str(j), "source": "stub", "major_version": 25})
    monkeypatch.setattr(routing_toolset, "PINNED_FREEROUTING_SHA256", fake_sha)
    monkeypatch.setattr(routing_toolset, "verify_freerouting_jar", lambda j, expected_sha256=fake_sha: fake_sha)
    monkeypatch.setattr(routing_toolset, "custom_rules_not_seen", lambda _p: [])
    monkeypatch.setattr(routing_toolset, "managed_pair_clearances", lambda _p: ([], []))

    def fake_export(pcb_path: Path, work_dir: Path) -> dict[str, Any]:
        work_dir.mkdir(parents=True, exist_ok=True)
        dsn = work_dir / "board.dsn"
        dsn.write_text(SAMPLE_DSN, encoding="utf-8")
        return {
            "source_pcb": str(pcb_path),
            "snapshot_pcb": str(pcb_path),
            "source_sha256": "stub",
            "dsn_path": str(dsn),
            "exporter": "stub pcbnew ExportSpecctraDSN",
        }

    def fake_run(dsn_path: Path, ses_path: Path, **kwargs: Any) -> dict[str, Any]:
        run_calls.append({"dsn": Path(dsn_path).read_text(encoding="utf-8"), **kwargs})
        Path(ses_path).write_text("(session stub)\n", encoding="utf-8")
        return {"self_reported_unrouted": 0}

    def fake_import(export: dict[str, Any], ses_path: Path, work_dir: Path) -> dict[str, Any]:
        return {
            "trace_specs": [],
            "via_specs": [],
            "expected_copper": [],
            "removed_copper": 0,
            "import": {"skipped_items": 0},
        }

    seq_iter = iter(open_sequence)

    def fake_measure(_pcb: Path) -> tuple[int, dict[str, int]]:
        val = next(seq_iter)
        return val, ({"LED_ANODE": val} if val > 0 else {})

    monkeypatch.setattr(routing_toolset, "export_dsn_with_kicad", fake_export)
    monkeypatch.setattr(routing_toolset, "run_freerouting", fake_run)
    monkeypatch.setattr(routing_toolset, "import_ses_with_kicad", fake_import)
    monkeypatch.setattr(fs, "_measure_open", fake_measure)
    monkeypatch.setattr(
        fs,
        "_stage_copper_diff",
        lambda _src, _final: {"trace_specs": [], "via_specs": [], "expected_copper": []},
    )


def test_propose_refuses_unverified_jar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _make_synthetic_project(tmp_path)
    fake_java = tmp_path / "java"
    fake_java.write_text("#!/bin/sh\n")
    bad_jar = tmp_path / "bad.jar"
    bad_jar.write_bytes(b"corrupt")
    monkeypatch.setenv("FREEROUTING_JAR_PATH", str(bad_jar))
    monkeypatch.setattr(routing_toolset, "find_java", lambda _p=None: fake_java)

    res = fs.propose_staged_freerouting(pcb, [["LED_ANODE"]], output_dir=tmp_path / "out")
    assert res["status"] == "incomplete"
    assert "SHA-256 mismatch" in res["reason"]


def test_propose_staged_runs_subsets_with_pass_limit_and_plateau_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pcb = _make_synthetic_project(tmp_path)
    before_bytes = pcb.read_bytes()
    calls: list[dict[str, Any]] = []
    # initial=3, after stage 1=2 (improved), after stage 2=2 (plateau!)
    _stub_pipeline(monkeypatch, tmp_path, open_sequence=[3, 2, 2], run_calls=calls)

    res = fs.propose_staged_freerouting(
        pcb,
        [{"name": "power", "nets": ["VCC"], "max_passes": 40}, ["SIG_A"]],
        max_passes=12,
        output_dir=tmp_path / "out",
    )
    assert res["status"] == "pending_confirmation"
    assert pcb.read_bytes() == before_bytes  # source board untouched
    assert len(calls) == 2
    assert calls[0]["max_passes"] == 40
    assert calls[1]["max_passes"] == 12
    assert "(net VCC" in calls[0]["dsn"]
    assert "(net SIG_B" not in calls[0]["dsn"]
    assert "(net SIG_A" in calls[1]["dsn"]
    assert res["stages"][0]["plateaued"] is False
    assert res["stages"][1]["plateaued"] is True
    assert res["stages"][1]["placement_hint"]["bottleneck_net"] == "LED_ANODE"
    assert len(res["plateau_hints"]) == 1
    assert "verify_board PASS" in res["note"]


def test_confirm_staged_applies_new_revision_and_is_single_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pcb = _make_synthetic_project(tmp_path)
    calls: list[dict[str, Any]] = []
    _stub_pipeline(monkeypatch, tmp_path, open_sequence=[3, 0], run_calls=calls)

    prop = fs.propose_staged_freerouting(pcb, [["SIG_A"]], output_dir=tmp_path / "out")
    assert prop["status"] == "pending_confirmation"

    done = fs.confirm_staged_freerouting(
        pcb,
        prop["revision_token"],
        drc=lambda _p: {"violations": [], "unconnected_items": []},
    )
    assert done["status"] == "confirmed"
    assert Path(done["output_pcb"]).is_file()
    assert done["drc_after"] == {"violation_count": 0, "unconnected_count": 0}
    assert "verify_board PASS" in done["note"]

    # Single-use token: second confirm refused.
    again = fs.confirm_staged_freerouting(pcb, prop["revision_token"])
    assert again["status"] == "error"


def test_confirm_staged_drift_guard_refuses_modified_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pcb = _make_synthetic_project(tmp_path)
    calls: list[dict[str, Any]] = []
    _stub_pipeline(monkeypatch, tmp_path, open_sequence=[3, 0], run_calls=calls)

    prop = fs.propose_staged_freerouting(pcb, [["SIG_A"]], output_dir=tmp_path / "out")
    # Mutate project file after propose -> drift guard must fire.
    from tests import _kicad_faults

    pro = pcb.with_suffix(".kicad_pro")
    _kicad_faults.drift(pro)

    res = fs.confirm_staged_freerouting(pcb, prop["revision_token"])
    assert res["status"] == "error"
    assert "changed since propose_staged_freerouting" in res["reason"]


def test_confirm_staged_lock_guard_refuses_open_in_kicad(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pcb = _make_synthetic_project(tmp_path)
    calls: list[dict[str, Any]] = []
    _stub_pipeline(monkeypatch, tmp_path, open_sequence=[3, 0], run_calls=calls)

    prop = fs.propose_staged_freerouting(pcb, [["SIG_A"]], output_dir=tmp_path / "out")
    lock_file = pcb.parent / f"~{pcb.name}.lck"
    lock_file.write_text("locked", encoding="utf-8")

    res = fs.confirm_staged_freerouting(pcb, prop["revision_token"])
    assert res["ok"] is False
    assert res["code"] == "file_open_in_kicad"


def test_confirm_staged_self_check_fires_write_not_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pcb = _make_synthetic_project(tmp_path)
    before_bytes = pcb.read_bytes()
    out_dir = tmp_path / "out"
    token = fs._PENDING.issue(
        pcb,
        {
            "out_dir": str(out_dir),
            "trace_specs": [],
            "via_specs": [],
            "expected_copper": [("segment", (0.0, 0.0, 1.0, 1.0), 0.2, "F.Cu", "SIG_A")],
            "stages": [],
            "dsn_warnings": [],
            "plateau_hints": [],
        },
    )
    # Simulate a corrupted write where reloaded copper differs from expected_copper.
    from collections import Counter

    monkeypatch.setattr(
        routing_toolset,
        "raw_copper_delta",
        lambda _before, _after: {"added": Counter(), "removed": Counter()},
    )

    res = fs.confirm_staged_freerouting(pcb, token)
    assert res["ok"] is False
    assert res["code"] == checkpoint.WRITE_NOT_VERIFIED
    assert pcb.read_bytes() == before_bytes
    assert not out_dir.exists()


# ---------------------------------------------------------------------------
# Round 1 review regression tests (BLOCKS 1-5, FOLLOW-UP 3-5)
# ---------------------------------------------------------------------------


def test_propose_uses_verified_tools_jar_without_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pcb = _make_synthetic_project(tmp_path)
    monkeypatch.delenv("FREEROUTING_JAR_PATH", raising=False)
    jar_dir = pcb.parent / ".tools" / f"freerouting-{routing_toolset.PINNED_FREEROUTING_VERSION}"
    jar_dir.mkdir(parents=True)
    jar = jar_dir / f"freerouting-{routing_toolset.PINNED_FREEROUTING_VERSION}.jar"
    data = b"verified-tools-jar"
    jar.write_bytes(data)
    fake_sha = hashlib.sha256(data).hexdigest()

    fake_java = tmp_path / "java"
    fake_java.write_text("#!/bin/sh\n")
    monkeypatch.setattr(routing_toolset, "PINNED_FREEROUTING_SHA256", fake_sha)
    monkeypatch.setattr(routing_toolset, "find_java", lambda _p=None: fake_java)
    monkeypatch.setattr(routing_toolset, "java_report", lambda j: {"path": str(j), "source": "stub", "major_version": 25})
    monkeypatch.setattr(routing_toolset, "custom_rules_not_seen", lambda _p: [])
    monkeypatch.setattr(routing_toolset, "managed_pair_clearances", lambda _p: ({}, []))

    seen_argv: list[list[str]] = []

    def fake_export(pcb_path: Path, work_dir: Path) -> dict[str, Any]:
        work_dir.mkdir(parents=True, exist_ok=True)
        dsn = work_dir / "board.dsn"
        dsn.write_text(SAMPLE_DSN, encoding="utf-8")
        return {
            "source_pcb": str(pcb_path),
            "snapshot_pcb": str(pcb_path),
            "source_sha256": "stub",
            "dsn_path": str(dsn),
            "exporter": "stub",
        }

    def fake_subprocess_run(args: list[str], **_kwargs: Any) -> Any:
        seen_argv.append(list(args))
        out_idx = args.index("-do") + 1
        Path(args[out_idx]).write_text("(session stub)\n", encoding="utf-8")

        class _Proc:
            returncode = 0
            stdout = b""
            stderr = b""

        return _Proc()

    monkeypatch.setattr(routing_toolset, "export_dsn_with_kicad", fake_export)
    monkeypatch.setattr(routing_toolset.subprocess, "run", fake_subprocess_run)
    monkeypatch.setattr(
        routing_toolset,
        "import_ses_with_kicad",
        lambda _e, _s, _w: {
            "trace_specs": [],
            "via_specs": [],
            "expected_copper": [],
            "removed_copper": 0,
            "import": {"skipped_items": 0, "new_items_on_no_net": 0, "ignored_wire_shapes": 0,
                       "arcs_not_applied": 0, "unexpected": {"segment": 0, "via": 0, "arc": 0}},
        },
    )
    monkeypatch.setattr(fs, "_measure_open", lambda _p: (0, {}))
    monkeypatch.setattr(fs, "_stage_copper_diff", lambda _a, _b: {"trace_specs": [], "via_specs": [], "expected_copper": []})

    res = fs.propose_staged_freerouting(pcb, [["SIG_A"]], output_dir=tmp_path / "out")
    assert res["status"] == "pending_confirmation", res
    assert len(seen_argv) == 1
    assert str(jar) in seen_argv[0]


def test_propose_refuses_lock_all_existing_false(tmp_path: Path) -> None:
    pcb = _make_synthetic_project(tmp_path)
    res = fs.propose_staged_freerouting(pcb, [["SIG_A"]], lock_all_existing=False, output_dir=tmp_path / "out")
    assert res["status"] == "error"
    assert res["ok"] is False
    assert "lock_all_existing=False" in res["reason"]


def test_propose_refuses_stage_targeting_locked_net(tmp_path: Path) -> None:
    pcb = _make_synthetic_project(tmp_path)
    res = fs.propose_staged_freerouting(
        pcb, [["VCC", "SIG_A"]], lock_nets=["VCC"], output_dir=tmp_path / "out"
    )
    assert res["status"] == "error"
    assert res["ok"] is False
    assert "VCC" in res["reason"]


def test_confirm_staged_drc_missing_or_invalid_keys_is_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pcb = _make_synthetic_project(tmp_path)
    calls: list[dict[str, Any]] = []
    _stub_pipeline(monkeypatch, tmp_path, open_sequence=[3, 0, 3, 0], run_calls=calls)

    prop = fs.propose_staged_freerouting(pcb, [["SIG_A"]], output_dir=tmp_path / "out1")
    res_missing = fs.confirm_staged_freerouting(pcb, prop["revision_token"], drc=lambda _p: {"status": "error"})
    assert res_missing["drc_after"]["status"] == "incomplete"

    prop2 = fs.propose_staged_freerouting(pcb, [["SIG_A"]], output_dir=tmp_path / "out2")
    res_bad = fs.confirm_staged_freerouting(
        pcb, prop2["revision_token"], drc=lambda _p: {"violations": "oops", "unconnected_items": []}
    )
    assert res_bad["drc_after"]["status"] == "incomplete"


def test_filter_dsn_nets_prunes_dangling_class_class() -> None:
    dsn = """(pcb board.dsn
  (network
    (net VCC (pins R1-1 U1-1))
    (net SIG_A (pins R1-2 U1-2))
    (net SIG_B (pins R2-1 U1-3))
    (class kicad_default SIG_A
      (rule (width 200))
    )
    (class Signal SIG_B
      (rule (width 200))
    )
    (class Power VCC
      (rule (width 500))
    )
    (class_class (classes kicad_default Power)
      (rule (clearance 400))
    )
    (class_class (classes kicad_default Signal)
      (rule (clearance 300))
    )
  )
)
"""
    filtered, report = fs.filter_dsn_nets(dsn, ["SIG_A", "SIG_B"])
    assert "Power" in report["dropped_classes"]
    assert "kicad_default Power" in report["class_class_pruned"]
    assert "kicad_default Signal" not in report["class_class_pruned"]
    assert "(class Power" not in filtered
    assert "Power" not in filtered
    assert "(class_class" in filtered
    assert "(classes kicad_default Signal)" in filtered
    fs._parse_dsn(filtered)


def test_stage_copper_diff_refuses_mismatched_counts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _make_synthetic_project(tmp_path)
    from collections import Counter

    monkeypatch.setattr(
        routing_toolset.krt_backend,
        "route_delta",
        lambda _a, _b: {"trace_specs": [{"start": [0, 0], "end": [1, 1]}], "via_specs": []},
    )
    monkeypatch.setattr(
        routing_toolset,
        "raw_copper_delta",
        lambda _a, _b: {"added": Counter(), "removed": Counter()},
    )
    with pytest.raises(ValueError, match="mismatch"):
        fs._stage_copper_diff(pcb, pcb)


def test_propose_surfaces_ses_import_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _make_synthetic_project(tmp_path)
    calls: list[dict[str, Any]] = []
    _stub_pipeline(monkeypatch, tmp_path, open_sequence=[3, 1], run_calls=calls)
    monkeypatch.setattr(
        routing_toolset,
        "import_ses_with_kicad",
        lambda _e, _s, _w: {
            "trace_specs": [],
            "via_specs": [],
            "expected_copper": [],
            "removed_copper": 1,
            "import": {
                "skipped_items": 2,
                "new_items_on_no_net": 0,
                "ignored_wire_shapes": 0,
                "arcs_not_applied": 1,
                "unexpected": {"segment": 0, "via": 0, "arc": 0},
            },
        },
    )
    res = fs.propose_staged_freerouting(pcb, [["SIG_A"]], output_dir=tmp_path / "out")
    assert res["status"] == "pending_confirmation"
    assert res["requires_acknowledgement"] is True
    assert "ses_import_incomplete" in res["router_flags"]
    assert "arcs_not_applied" in res["router_flags"]
    assert "existing_copper_removed" in res["router_flags"]


def test_propose_returns_incomplete_on_malformed_dsn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _make_synthetic_project(tmp_path)
    calls: list[dict[str, Any]] = []
    _stub_pipeline(monkeypatch, tmp_path, open_sequence=[3, 3], run_calls=calls)

    def bad_export(pcb_path: Path, work_dir: Path) -> dict[str, Any]:
        work_dir.mkdir(parents=True, exist_ok=True)
        dsn = work_dir / "board.dsn"
        dsn.write_text("(pcb unclosed", encoding="utf-8")
        return {"source_pcb": str(pcb_path), "snapshot_pcb": str(pcb_path), "source_sha256": "stub", "dsn_path": str(dsn)}

    monkeypatch.setattr(routing_toolset, "export_dsn_with_kicad", bad_export)
    res = fs.propose_staged_freerouting(pcb, [["SIG_A"]], output_dir=tmp_path / "out")
    assert res["status"] == "incomplete"
    assert "invalid DSN" in res["reason"]


def test_confirm_staged_self_check_refuses_removed_copper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pcb = _make_synthetic_project(tmp_path)
    out_dir = tmp_path / "out"
    token = fs._PENDING.issue(
        pcb,
        {
            "out_dir": str(out_dir),
            "trace_specs": [],
            "via_specs": [],
            "expected_copper": [],
            "stages": [],
            "dsn_warnings": [],
            "plateau_hints": [],
            "router_flags": [],
        },
    )
    from collections import Counter

    monkeypatch.setattr(
        routing_toolset,
        "raw_copper_delta",
        lambda _b, _a: {"added": Counter(), "removed": Counter({("segment", (0, 0, 1, 1), 0.2, "F.Cu", "GND"): 1})},
    )
    res = fs.confirm_staged_freerouting(pcb, token)
    assert res["ok"] is False
    assert res["code"] == checkpoint.WRITE_NOT_VERIFIED
    assert not out_dir.exists()


def test_filter_dsn_nets_reports_missing_targets_and_propose_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _filtered, report = fs.filter_dsn_nets(SAMPLE_DSN, ["NO_SUCH_NET"])
    assert report["nets_missing"] == ["NO_SUCH_NET"]

    pcb = _make_synthetic_project(tmp_path)
    calls: list[dict[str, Any]] = []
    _stub_pipeline(monkeypatch, tmp_path, open_sequence=[3, 3], run_calls=calls)
    res = fs.propose_staged_freerouting(pcb, [["NO_SUCH_NET"]], output_dir=tmp_path / "out")
    assert res["status"] == "incomplete"
    assert "NO_SUCH_NET" in res["reason"]


# ---------------------------------------------------------------------------
# Issue 541: pour/corridor keepouts, sense/power first then lock, separate steps
# ---------------------------------------------------------------------------

SAMPLE_DSN_WITH_UNIT = """(pcb board.dsn
  (resolution um 10)
  (unit um)
  (structure
    (layer F.Cu (type signal))
    (layer B.Cu (type signal))
  )
  (network
    (net VCC (pins R1-1 U1-1))
    (net SIG_A (pins R1-2 U1-2))
    (net SIG_B (pins R2-1 U1-3))
    (net GND (pins R2-2 U1-4))
    (class kicad_default SIG_A SIG_B
      (circuit (use_via Via))
      (rule (width 200) (clearance 200))
    )
    (class Power VCC GND
      (circuit (use_via Via_PWR))
      (rule (width 500) (clearance 250))
    )
  )
  (wiring
    (wire (path F.Cu 200 0 0 100 0) (net GND) (type fix))
  )
)
"""


def _add_raw_zone_to_pcb(pcb: Path, zone_sexp: Any) -> None:
    """Append a zone S-expression node to a tmp_path board through write_layer (never raw text)."""
    from boardproof import write_layer

    root = write_layer.load(pcb)
    root.children.append(zone_sexp)
    write_layer.save(root, pcb)


def test_extract_pour_keepouts_reads_raw_pours_and_skips_rule_areas(tmp_path: Path) -> None:
    from kicad_tools.sexp import SExp

    pcb = _make_synthetic_project(tmp_path)
    pour = SExp.list("zone",
        SExp.list("net", 1),
        SExp.list("net_name", "GND"),
        SExp.list("name", "gnd_pour"),
        SExp.list("layer", "F.Cu"),
        SExp.list("polygon",
            SExp.list("pts",
                SExp.list("xy", 1.0, 2.0),
                SExp.list("xy", 10.0, 2.0),
                SExp.list("xy", 10.0, 8.0),
                SExp.list("xy", 1.0, 8.0),
            ),
        ),
    )
    rule_area = SExp.list("zone",
        SExp.list("name", "ant_keepout"),
        SExp.list("layer", "F.Cu"),
        SExp.list("keepout",
            SExp.list("tracks", "not_allowed"),
        ),
        SExp.list("polygon",
            SExp.list("pts",
                SExp.list("xy", 20.0, 20.0),
                SExp.list("xy", 25.0, 20.0),
                SExp.list("xy", 25.0, 25.0),
            ),
        ),
    )
    _add_raw_zone_to_pcb(pcb, pour)
    _add_raw_zone_to_pcb(pcb, rule_area)

    keepouts = fs.extract_pour_keepouts(pcb)
    assert len(keepouts) == 1
    assert keepouts[0]["source"] == "copper_pour"
    assert keepouts[0]["net"] == "GND"
    assert keepouts[0]["layers"] == ["F.Cu"]
    assert keepouts[0]["polygon"] == [[1.0, 2.0], [10.0, 2.0], [10.0, 8.0], [1.0, 8.0]]


def test_extract_pour_keepouts_fails_closed_on_bad_layer_or_missing_polygon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_tools.sexp import SExp
    from boardproof import raw_geometry, write_layer

    pcb = _make_synthetic_project(tmp_path)

    root_bad_layer = write_layer.load(pcb)
    root_bad_layer.children.append(
        SExp.list("zone",
            SExp.list("name", "bad_layer_zone"),
            SExp.list("layer", "InnerMystery.Cu"),
            SExp.list("polygon",
                SExp.list("pts",
                    SExp.list("xy", 0.0, 0.0),
                    SExp.list("xy", 5.0, 0.0),
                    SExp.list("xy", 5.0, 5.0),
                ),
            ),
        ),
    )
    monkeypatch.setattr(write_layer, "load", lambda _p: root_bad_layer)
    with pytest.raises(raw_geometry.RawGeometryError):
        fs.extract_pour_keepouts(pcb)

    monkeypatch.undo()
    root_no_poly = write_layer.load(pcb)
    root_no_poly.children.append(
        SExp.list("zone",
            SExp.list("name", "no_poly_zone"),
            SExp.list("layer", "F.Cu"),
        ),
    )
    monkeypatch.setattr(write_layer, "load", lambda _p: root_no_poly)
    with pytest.raises(raw_geometry.RawGeometryError, match="polygon"):
        fs.extract_pour_keepouts(pcb)


def test_add_dsn_keepouts_scales_to_unit_negates_y_and_parses() -> None:
    keepouts = [
        {
            "name": "gnd_corridor",
            "source": "corridor",
            "layers": ["F.Cu", "B.Cu"],
            "polygon": [[1.0, 2.0], [3.5, 2.0], [3.5, 4.25]],
        }
    ]
    out, report = fs.add_dsn_keepouts(SAMPLE_DSN_WITH_UNIT, keepouts)
    assert report["keepouts_added"] == 2
    assert report["unit"] == "um"
    assert report["unit_per_mm"] == 1000.0
    assert report["by_source"] == {"corridor": 1}
    assert '(keepout "gnd_corridor"' in out
    assert "(polygon F.Cu 0 1000 -2000 3500 -2000 3500 -4250)" in out
    assert "(polygon B.Cu 0 1000 -2000 3500 -2000 3500 -4250)" in out
    fs._parse_dsn(out)


def test_add_dsn_keepouts_fails_closed_on_missing_unit_or_unknown_layer() -> None:
    ko = [{"name": "c1", "layers": ["F.Cu"], "polygon": [[0, 0], [1, 0], [1, 1]]}]
    # SAMPLE_DSN has no (unit ...) declaration.
    with pytest.raises(ValueError, match="unit"):
        fs.add_dsn_keepouts(SAMPLE_DSN, ko)

    bad_layer_ko = [{"name": "c1", "layers": ["In99.Cu"], "polygon": [[0, 0], [1, 0], [1, 1]]}]
    with pytest.raises(ValueError, match="not declared"):
        fs.add_dsn_keepouts(SAMPLE_DSN_WITH_UNIT, bad_layer_ko)

    no_struct = "(pcb x (unit um) (network))"
    with pytest.raises(ValueError, match="structure"):
        fs.add_dsn_keepouts(no_struct, ko)


def test_propose_staged_injects_pour_and_corridor_keepouts_and_locks_prior_stages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_tools.sexp import SExp

    pcb = _make_synthetic_project(tmp_path)
    _add_raw_zone_to_pcb(
        pcb,
        SExp.list("zone",
            SExp.list("net", 1),
            SExp.list("net_name", "GND"),
            SExp.list("name", "gnd_pour"),
            SExp.list("layer", "B.Cu"),
            SExp.list("polygon",
                SExp.list("pts",
                    SExp.list("xy", 0.0, 0.0),
                    SExp.list("xy", 10.0, 0.0),
                    SExp.list("xy", 10.0, 10.0),
                    SExp.list("xy", 0.0, 10.0),
                ),
            ),
        ),
    )

    calls: list[dict[str, Any]] = []
    _stub_pipeline(monkeypatch, tmp_path, open_sequence=[3, 2, 0], run_calls=calls)

    # Override fake_export to emit a DSN with (unit um).
    def export_with_unit(pcb_path: Path, work_dir: Path) -> dict[str, Any]:
        work_dir.mkdir(parents=True, exist_ok=True)
        dsn = work_dir / "board.dsn"
        dsn.write_text(SAMPLE_DSN_WITH_UNIT, encoding="utf-8")
        return {
            "source_pcb": str(pcb_path),
            "snapshot_pcb": str(pcb_path),
            "source_sha256": "stub",
            "dsn_path": str(dsn),
            "exporter": "stub",
        }

    import_calls = {"n": 0}

    def staged_import(_e: dict[str, Any], _s: Path, _w: Path) -> dict[str, Any]:
        import_calls["n"] += 1
        net = "SIG_A" if import_calls["n"] == 1 else "VCC"
        return {
            "trace_specs": [{"net": net, "layer": "F.Cu", "start": [0, 0], "end": [1, 0], "width_mm": 0.2}],
            "via_specs": [],
            "expected_copper": [],
            "removed_copper": 0,
            "import": {"skipped_items": 0},
        }

    monkeypatch.setattr(routing_toolset, "export_dsn_with_kicad", export_with_unit)
    monkeypatch.setattr(routing_toolset, "import_ses_with_kicad", staged_import)
    monkeypatch.setattr(routing_toolset, "_apply_specs", lambda *a, **kw: {"status": "ok"})

    res = fs.propose_staged_freerouting(
        pcb,
        [
            {"name": "sense_first", "role": "sense", "nets": ["SIG_A"], "max_passes": 15},
            {"name": "power_second", "role": "power", "nets": ["VCC"], "max_passes": 25},
        ],
        keepout_pours=True,
        keepout_corridors=[
            {"name": "gnd_corridor", "layers": ["F.Cu"], "polygon": [[2, 2], [4, 2], [4, 6], [2, 6]]}
        ],
        output_dir=tmp_path / "out",
    )
    assert res["status"] == "pending_confirmation", res
    assert len(calls) == 2
    for call in calls:
        assert '(keepout "pour_1_gnd_pour"' in call["dsn"]
        assert '(keepout "gnd_corridor"' in call["dsn"]

    assert res["dsn_keepouts"] == {
        "keepout_pours": True,
        "pour_keepout_count": 1,
        "corridor_keepout_count": 1,
    }
    assert [s["role"] for s in res["stage_order"]] == ["sense", "power"]
    assert res["stages"][0]["locked_from_prior_stages"] == []
    assert res["stages"][1]["locked_from_prior_stages"] == ["SIG_A"]
    assert res["stages"][0]["lock_after"] is True
    assert res["stages"][1]["lock_after"] is True

    # Separate steps note present on both propose and confirm.
    for text in (res["separate_steps"], res["note"]):
        assert "propose_pad_stitching_vias" in text
        assert "488" in text
        assert "propose_testpoint_placement" in text
        assert "522" in text
        assert "propose_zone_refill" in text
        assert "No custom A*" in text

    done = fs.confirm_staged_freerouting(
        pcb, res["revision_token"], drc=lambda _p: {"violations": [], "unconnected_items": []}
    )
    assert done["status"] == "confirmed"
    assert "propose_pad_stitching_vias" in done["separate_steps"]
    assert "No custom A*" in done["note"]


def test_propose_refuses_lock_after_false_and_invalid_corridors(tmp_path: Path) -> None:
    pcb = _make_synthetic_project(tmp_path)

    bad_lock = fs.propose_staged_freerouting(
        pcb, [{"name": "sense", "nets": ["SIG_A"], "lock_after": False}], output_dir=tmp_path / "out1"
    )
    assert bad_lock["status"] == "error"
    assert bad_lock["ok"] is False
    assert "lock_after=False" in bad_lock["reason"]

    bad_poly = fs.propose_staged_freerouting(
        pcb,
        [["SIG_A"]],
        keepout_corridors=[{"name": "c", "layers": ["F.Cu"], "polygon": [[0, 0], [1, 1]]}],
        output_dir=tmp_path / "out2",
    )
    assert bad_poly["status"] == "error"
    assert bad_poly["ok"] is False
    assert "at least 3" in bad_poly["reason"]

    bad_bool = fs.propose_staged_freerouting(
        pcb,
        [["SIG_A"]],
        keepout_corridors=[{"name": "c", "layers": ["F.Cu"], "polygon": [[True, 0], [1, 0], [1, 1]]}],
        output_dir=tmp_path / "out3",
    )
    assert bad_bool["status"] == "error"
    assert bad_bool["ok"] is False
    assert "numbers" in bad_bool["reason"]

    bad_layer = fs.propose_staged_freerouting(
        pcb,
        [["SIG_A"]],
        keepout_corridors=[{"name": "c", "layers": ["NoSuch.Cu"], "polygon": [[0, 0], [1, 0], [1, 1]]}],
        output_dir=tmp_path / "out4",
    )
    assert bad_layer["status"] == "error"
    assert bad_layer["ok"] is False


def test_dsn_parser_handles_string_quote_directive() -> None:
    """KiCad ExportSpecctraDSN emits (string_quote ") in (parser ...); it must not open a string."""
    dsn = """(pcb board.dsn
  (parser
    (string_quote ")
    (space_in_quoted_tokens on)
  )
  (resolution um 10)
  (unit um)
  (structure
    (layer F.Cu (type signal))
  )
  (network
    (net SIG_A (pins R1-1 U1-1))
    (class kicad_default SIG_A (rule (width 200)))
  )
)
"""
    filtered, report = fs.filter_dsn_nets(dsn, ["SIG_A"])
    assert report["nets_kept"] == ["SIG_A"]
    assert '(string_quote ")' in filtered
    out, ko_report = fs.add_dsn_keepouts(
        filtered,
        [{"name": "k1", "source": "corridor", "layers": ["F.Cu"], "polygon": [[0, 0], [1, 0], [1, 1]]}],
    )
    assert ko_report["keepouts_added"] == 1
    assert '(string_quote ")' in out
    fs._parse_dsn(out)


# ---------------------------------------------------------------------------
# Round 0 review fixes (BLOCKS 1-3, FOLLOW-UP 1-4)
# ---------------------------------------------------------------------------


def test_add_dsn_keepouts_refuses_structure_without_layer_declarations() -> None:
    """BLOCKS #1: empty declared_layers must fail closed, not skip layer validation."""
    dsn = "(pcb x (unit um) (structure (boundary (path pcb 0 0 0 1000 0 1000 1000))) (network))"
    ko = [{"name": "c1", "layers": ["In99.Cu"], "polygon": [[0, 0], [1, 0], [1, 1]]}]
    with pytest.raises(ValueError, match="layer|not declared"):
        fs.add_dsn_keepouts(dsn, ko)


def test_locked_from_prior_stages_excludes_zero_copper_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BLOCKS #2: a stage that emitted zero traces/vias must not appear in locked_from_prior_stages."""
    pcb = _make_synthetic_project(tmp_path)
    calls: list[dict[str, Any]] = []
    _stub_pipeline(monkeypatch, tmp_path, open_sequence=[3, 3, 2, 2], run_calls=calls)

    # Override export to emit (unit um) and import to yield no copper in stage 1, copper in stage 2.
    def export_with_unit(pcb_path: Path, work_dir: Path) -> dict[str, Any]:
        work_dir.mkdir(parents=True, exist_ok=True)
        dsn = work_dir / "board.dsn"
        dsn.write_text(SAMPLE_DSN_WITH_UNIT, encoding="utf-8")
        return {"source_pcb": str(pcb_path), "snapshot_pcb": str(pcb_path), "source_sha256": "stub", "dsn_path": str(dsn)}

    import_calls = {"n": 0}

    def staged_import(_e: dict[str, Any], _s: Path, _w: Path) -> dict[str, Any]:
        import_calls["n"] += 1
        if import_calls["n"] == 1:
            return {"trace_specs": [], "via_specs": [], "expected_copper": [], "removed_copper": 0, "import": {"skipped_items": 0}}
        return {
            "trace_specs": [{"net": "VCC", "layer": "F.Cu", "start": [0, 0], "end": [1, 0], "width_mm": 0.2}],
            "via_specs": [],
            "expected_copper": [],
            "removed_copper": 0,
            "import": {"skipped_items": 0},
        }

    monkeypatch.setattr(routing_toolset, "export_dsn_with_kicad", export_with_unit)
    monkeypatch.setattr(routing_toolset, "import_ses_with_kicad", staged_import)
    monkeypatch.setattr(routing_toolset, "_apply_specs", lambda *a, **kw: {"status": "ok"})

    res = fs.propose_staged_freerouting(
        pcb,
        [
            {"name": "empty_sense", "role": "sense", "nets": ["SIG_A"]},
            {"name": "power", "role": "power", "nets": ["VCC"]},
            {"name": "rest", "role": "signal", "nets": ["SIG_B"]},
        ],
        keepout_pours=False,
        output_dir=tmp_path / "out",
    )
    assert res["status"] == "pending_confirmation", res
    assert res["stages"][1]["locked_from_prior_stages"] == []
    assert res["stages"][2]["locked_from_prior_stages"] == ["VCC"]


def test_extract_pour_keepouts_refuses_arc_missing_layer_and_holes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BLOCKS #3 (arc & missing layer) + FOLLOW-UP #1 (zone.holes)."""
    from kicad_tools.sexp import SExp
    from boardproof import write_layer

    pcb = _make_synthetic_project(tmp_path)

    # Arc segment in outline.
    root_arc = write_layer.load(pcb)
    root_arc.children.append(
        SExp.list("zone",
            SExp.list("name", "arc_zone"),
            SExp.list("layer", "F.Cu"),
            SExp.list("polygon",
                SExp.list("pts",
                    SExp.list("xy", 0.0, 0.0),
                    SExp.list("arc",
                        SExp.list("start", 0.0, 0.0),
                        SExp.list("mid", 1.0, 1.0),
                        SExp.list("end", 2.0, 0.0),
                    ),
                    SExp.list("xy", 2.0, 2.0),
                ),
            ),
        ),
    )
    monkeypatch.setattr(write_layer, "load", lambda _p: root_arc)
    with pytest.raises(ValueError, match="arc"):
        fs.extract_pour_keepouts(pcb)

    # Missing (layer ...) / (layers ...).
    monkeypatch.undo()
    root_no_layer = write_layer.load(pcb)
    root_no_layer.children.append(
        SExp.list("zone",
            SExp.list("name", "no_layer_zone"),
            SExp.list("polygon",
                SExp.list("pts",
                    SExp.list("xy", 0.0, 0.0),
                    SExp.list("xy", 5.0, 0.0),
                    SExp.list("xy", 5.0, 5.0),
                ),
            ),
        ),
    )
    monkeypatch.setattr(write_layer, "load", lambda _p: root_no_layer)
    with pytest.raises(ValueError, match="layer"):
        fs.extract_pour_keepouts(pcb)

    # Hole polygon inside pour zone.
    monkeypatch.undo()
    root_hole = write_layer.load(pcb)
    root_hole.children.append(
        SExp.list("zone",
            SExp.list("name", "hole_zone"),
            SExp.list("layer", "F.Cu"),
            SExp.list("polygon",
                SExp.list("pts",
                    SExp.list("xy", 0.0, 0.0),
                    SExp.list("xy", 10.0, 0.0),
                    SExp.list("xy", 10.0, 10.0),
                    SExp.list("xy", 0.0, 10.0),
                ),
            ),
            SExp.list("polygon",
                SExp.list("pts",
                    SExp.list("xy", 2.0, 2.0),
                    SExp.list("xy", 4.0, 2.0),
                    SExp.list("xy", 4.0, 4.0),
                ),
            ),
        ),
    )
    monkeypatch.setattr(write_layer, "load", lambda _p: root_hole)
    with pytest.raises(ValueError, match="hole"):
        fs.extract_pour_keepouts(pcb)


def test_validate_polygon_rejects_non_finite_coordinates(tmp_path: Path) -> None:
    """BLOCKS #3: NaN and Inf coordinates must be rejected."""
    with pytest.raises(ValueError, match="finite"):
        fs._validate_polygon([[float("nan"), 0.0], [1.0, 0.0], [1.0, 1.0]], "test")
    with pytest.raises(ValueError, match="finite"):
        fs._validate_polygon([[float("inf"), 0.0], [1.0, 0.0], [1.0, 1.0]], "test")

    pcb = _make_synthetic_project(tmp_path)
    res = fs.propose_staged_freerouting(
        pcb,
        [["SIG_A"]],
        keepout_corridors=[{"name": "bad", "layers": ["F.Cu"], "polygon": [[float("nan"), 0], [1, 0], [1, 1]]}],
        output_dir=tmp_path / "out",
    )
    assert res["status"] == "error"
    assert "finite" in res["reason"]


def test_add_dsn_keepouts_case_insensitive_unit_and_no_negative_zero() -> None:
    """FOLLOW-UP #2 (uppercase unit) and FOLLOW-UP #4 (0 instead of -0)."""
    dsn = """(pcb board.dsn
  (unit UM)
  (structure
    (layer F.Cu (type signal))
  )
  (network)
)
"""
    out, report = fs.add_dsn_keepouts(
        dsn,
        [{"name": "k1", "layers": ["F.Cu"], "polygon": [[0, 0], [1, 0], [1, 1]]}],
    )
    assert report["unit"] == "um"
    assert report["unit_per_mm"] == 1000.0
    assert "(polygon F.Cu 0 0 0 1000 0 1000 -1000)" in out
    assert "-0" not in out


def test_propose_refuses_non_bool_keepout_pours(tmp_path: Path) -> None:
    """FOLLOW-UP #3: non-boolean keepout_pours must be refused."""
    pcb = _make_synthetic_project(tmp_path)
    res = fs.propose_staged_freerouting(
        pcb, [["SIG_A"]], keepout_pours="false", output_dir=tmp_path / "out"  # type: ignore[arg-type]
    )
    assert res["status"] == "error"
    assert res["ok"] is False
    assert "boolean" in res["reason"]



