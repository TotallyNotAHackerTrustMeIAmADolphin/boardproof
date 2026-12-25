"""The real backends behind the runner's backend seam.

KiCadRoutingTools runs for real on a copy of a small fixture in ``tmp_path`` (about 4 s per
run). Freerouting needs Java and a jar the repository never bundles: its adapter is tested
at the subprocess boundary and its availability is reported honestly (UNAVAILABLE when the
jar is absent, never a failed attempt).
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path

import pytest

from boardproof import write_layer
from boardproof import rung_backends
from boardproof.routers import kicad_routing_tools as krt_tools
from tests._fixture_copy import copy_fixture

FIXTURES = Path(__file__).parent / "fixtures"
needs_krt = pytest.mark.needs_krt  # skip with the probe's reason, or fail in the gate run (build ticket 53)

KRT_BASELINE = {"escalation": "board", "grid_step_mm": None, "max_iterations": None, "ordering": None}
KICAD_SPECCTRA = rung_backends.routing_toolset.kicad_specctra_availability()
needs_kicad_python = pytest.mark.skipif(
    not KICAD_SPECCTRA["available"], reason=f"KiCad's bundled Python is not usable here: {KICAD_SPECCTRA['reason']}")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def stress_board(tmp_path):
    """krt_stress_congestion: 30x36 mm, a real sibling .kicad_pro, KRT routes it in ~4 s."""
    project = tmp_path / "proj"
    project.mkdir()
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_prl"):
        shutil.copy(FIXTURES / f"krt_stress_congestion{suffix}", project)
    return project / "krt_stress_congestion.kicad_pcb"


# --- the KiCadRoutingTools adapter, for real ---------------------------------------------


@needs_krt
def test_krt_adapter_reports_a_real_router_timeout_as_timeout(stress_board, tmp_path):
    before = _sha(stress_board)
    (tmp_path / "a").mkdir()
    outcome = rung_backends.krt_backend()(stress_board, dict(KRT_BASELINE), 1.0, tmp_path / "a" / "router.log")
    assert outcome["status"] == "timeout"
    assert outcome["cause"] == "router-timeout"
    assert _sha(stress_board) == before  # no partial output was adopted


def test_krt_adapter_refuses_a_lever_that_is_not_predeclared(stress_board, tmp_path):
    before = _sha(stress_board)
    (tmp_path / "a").mkdir()
    outcome = rung_backends.krt_backend()(
        stress_board, {**KRT_BASELINE, "clearance_mm": 0.05}, 60.0, tmp_path / "a" / "router.log"
    )
    assert outcome["status"] == "failure"
    assert outcome["cause"] == "router-failure"
    assert "clearance_mm" in outcome["facts"]["error"]
    assert _sha(stress_board) == before


def test_krt_adapter_refuses_a_board_with_a_filled_pour(tmp_path):
    src = FIXTURES / "zone_obstacle"
    project = tmp_path / "zone"
    copy_fixture(src, project)
    board = project / "zone_obstacle.kicad_pcb"
    (tmp_path / "a").mkdir()
    outcome = rung_backends.krt_backend()(board, dict(KRT_BASELINE), 60.0, tmp_path / "a" / "router.log")
    assert outcome["status"] == "failure"
    assert outcome["cause"] == "input-refused"
    assert "filled" in outcome["facts"]["error"]


# --- availability, honestly ------------------------------------------------------------------


def test_freerouting_is_unavailable_without_a_jar(monkeypatch):
    # Java is faked present, so the answer does not depend on the machine (issue 189).
    monkeypatch.delenv("FREEROUTING_JAR_PATH", raising=False)
    monkeypatch.setattr(rung_backends.routing_toolset, "find_java", lambda: Path("java"))
    result = rung_backends.freerouting_availability()
    assert result["available"] is False
    assert "FREEROUTING_JAR_PATH" in result["reason"]


def test_freerouting_is_unavailable_when_the_jar_path_is_not_a_file(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEROUTING_JAR_PATH", str(tmp_path / "missing.jar"))
    monkeypatch.setattr(rung_backends.routing_toolset, "find_java", lambda: Path("java"))
    result = rung_backends.freerouting_availability()
    assert result["available"] is False
    assert "FREEROUTING_JAR_PATH" in result["reason"]
    assert "does not point to a file" in result["reason"]


def test_freerouting_is_unavailable_without_java_and_says_java(tmp_path, monkeypatch):
    # Java is looked up first: with java missing the reason names java even though a jar is set.
    jar = tmp_path / "freerouting.jar"
    jar.write_bytes(b"x")
    monkeypatch.setenv("FREEROUTING_JAR_PATH", str(jar))
    monkeypatch.delenv("JAVA_PATH", raising=False)
    monkeypatch.setattr(rung_backends.routing_toolset.shutil, "which", lambda name: None)
    monkeypatch.setattr(rung_backends.routing_toolset, "_JAVA_CANDIDATE_GLOBS", {})
    result = rung_backends.freerouting_availability()
    assert result["available"] is False
    assert "java not found" in result["reason"]
    assert "FREEROUTING_JAR_PATH" not in result["reason"]


def test_freerouting_reports_java_first_when_java_and_the_jar_are_both_missing(monkeypatch):
    monkeypatch.delenv("FREEROUTING_JAR_PATH", raising=False)
    monkeypatch.delenv("JAVA_PATH", raising=False)
    monkeypatch.setattr(rung_backends.routing_toolset.shutil, "which", lambda name: None)
    monkeypatch.setattr(rung_backends.routing_toolset, "_JAVA_CANDIDATE_GLOBS", {})
    reason = rung_backends.freerouting_availability()["reason"]
    assert "java not found" in reason
    assert "FREEROUTING_JAR_PATH" not in reason


def test_freerouting_is_unavailable_when_the_jvm_cannot_load_the_jar(tmp_path, monkeypatch):
    jar = tmp_path / "freerouting.jar"
    jar.write_bytes(b"not a real jar")
    monkeypatch.setenv("FREEROUTING_JAR_PATH", str(jar))

    def fake_run(args, **kwargs):
        return subprocess.CompletedProcess(
            args, 1, b"", b"Exception in thread main java.lang.UnsupportedClassVersionError: class file version 69"
        )

    monkeypatch.setattr(rung_backends.subprocess, "run", fake_run)
    monkeypatch.setattr(rung_backends.routing_toolset, "find_java", lambda: Path("java"))
    result = rung_backends.freerouting_availability()
    assert result["available"] is False
    assert "UnsupportedClassVersionError" in result["reason"]


def test_freerouting_is_available_with_java_and_a_loadable_jar(tmp_path, monkeypatch):
    jar = tmp_path / "freerouting.jar"
    jar.write_bytes(b"jar bytes")
    monkeypatch.setenv("FREEROUTING_JAR_PATH", str(jar))
    monkeypatch.setattr(rung_backends.routing_toolset, "find_java", lambda: Path("java"))
    monkeypatch.setattr(
        rung_backends.subprocess, "run",
        lambda args, **kw: subprocess.CompletedProcess(args, 0, b"INFO   Freerouting v2.3.0 (build-date: 2025-01-01)", b""),
    )
    # KiCad's bundled Python is probed separately (its own tests: test_pcbnew_specctra.py)
    kicad = {"available": True, "reason": None, "python": "kicad-python", "pcbnew_version": "10.0.7"}
    monkeypatch.setattr(rung_backends, "_kicad_specctra_problem", lambda: (None, kicad))
    result = rung_backends.freerouting_availability()
    assert result["available"] is True
    assert (result["versions"]["kicad_python"], result["versions"]["pcbnew"]) == ("kicad-python", "10.0.7")
    assert result["versions"]["freerouting_jar_sha256"] == hashlib.sha256(b"jar bytes").hexdigest()
    assert result["versions"]["freerouting"] == "2.3.0"


# --- the Freerouting adapter at its subprocess boundary ----------------------------------------


_ONE_TRACK_SESSION = (
    '(session x (base_design x) (placement (resolution um 10)) (was_is) (routes (resolution um 10) '
    '(parser (host_cad "x") (host_version "1")) (library_out (padstack "Via[0-1]_800:400_um" '
    '(shape (circle F.Cu 8000 0 0)) (shape (circle B.Cu 8000 0 0)) (attach off))) (network_out '
    '(net SIG1 (wire (path F.Cu 2500 100000 -100000 200000 -100000))))))'
)


def _freerouting_writes(monkeypatch, session: str, during=None) -> None:
    def fake_freerouting(dsn, ses, **kwargs):
        if during is not None:
            during()
        Path(ses).write_text(session)
        return {"self_reported_score": 0.0}

    monkeypatch.setattr(rung_backends.routing_toolset, "run_freerouting", fake_freerouting)
    monkeypatch.setattr(rung_backends, "_freerouting_ready", lambda: None)


@needs_kicad_python
def test_freerouting_adapter_refuses_copper_that_is_not_the_routed_copys(stress_board, tmp_path, monkeypatch):
    """Delta review 1, finding 1: the adapter applies with the routed copy's raw copper as the
    expected copper. One trace end moved by 1 um in the specs (counts equal) is refused."""
    _freerouting_writes(monkeypatch, _ONE_TRACK_SESSION)
    real = krt_tools.route_delta

    def shifted(original, routed):
        delta = real(original, routed)
        spec = delta["trace_specs"][0]
        delta["trace_specs"][0] = {**spec, "end": [spec["end"][0] + 0.001, spec["end"][1]]}
        return delta

    monkeypatch.setattr(krt_tools, "route_delta", shifted)
    before = _sha(stress_board)
    (tmp_path / "a").mkdir()
    params = {"max_passes": 10, "optimization_strategy": None, "selection_strategy": None}

    outcome = rung_backends.freerouting_backend()(stress_board, params, 60.0, tmp_path / "a" / "router.log")

    assert (outcome["status"], outcome["facts"]["code"]) == ("failure", "write_not_verified"), outcome
    assert "not the routed copy's" in outcome["facts"]["error"]
    assert _sha(stress_board) == before


@needs_kicad_python
def test_freerouting_adapter_names_a_board_changed_during_routing(stress_board, tmp_path, monkeypatch):
    """Delta review 1, finding 3: the refusal reaches the batch record by its code."""
    edit = {"start": [30.0, 30.0], "end": [32.0, 30.0], "width_mm": 0.25, "layer": "F.Cu", "net": "SIG1"}
    _freerouting_writes(monkeypatch, _ONE_TRACK_SESSION,
                        during=lambda: rung_backends.routing_toolset._apply_specs(stress_board, [edit], []))
    (tmp_path / "a").mkdir()
    params = {"max_passes": 10, "optimization_strategy": None, "selection_strategy": None}

    outcome = rung_backends.freerouting_backend()(stress_board, params, 60.0, tmp_path / "a" / "router.log")

    assert (outcome["status"], outcome["facts"]["code"]) == ("failure", "board_changed_during_routing"), outcome
    segments = [c for c in write_layer.load(stress_board).children if c.name == "segment"]
    assert len(segments) == 1  # the user's edit; nothing of the routed copy reached the board


def test_freerouting_adapter_is_unavailable_without_kicads_python(stress_board, tmp_path, monkeypatch):
    """No silent fallback to another DSN writer: without KiCad's bundled Python the backend is
    UNAVAILABLE for the batch, and an attempt refuses before Freerouting runs."""
    monkeypatch.setattr(rung_backends, "_freerouting_probe", lambda: (None, "2.5.0"))
    monkeypatch.setenv(rung_backends.routing_toolset.KICAD_PYTHON_ENV, str(tmp_path / "missing" / "python.exe"))
    called = []
    monkeypatch.setattr(rung_backends.routing_toolset, "run_freerouting", lambda *a, **k: called.append(1))
    info = rung_backends.freerouting_availability()
    assert info["available"] is False and "KiCad" in info["reason"], info
    before = _sha(stress_board)
    (tmp_path / "a").mkdir()
    params = {"max_passes": 10, "optimization_strategy": None, "selection_strategy": None}
    outcome = rung_backends.freerouting_backend()(stress_board, params, 60.0, tmp_path / "a" / "router.log")
    assert (outcome["status"], outcome["cause"]) == ("failure", "router-failure")
    assert "KiCad" in outcome["facts"]["error"] and called == []
    assert _sha(stress_board) == before
