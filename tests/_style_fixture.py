"""Small schematics for the tests of check_schematic_style (issue 505), built through kicad_tools' S-expression model.

``Sheet`` collects items; ``save`` parses the composed tree and writes it with ``write_layer.save`` (tests only; no KiCad file is
edited as text). The library symbols are drawn like KiCad's own: a two-pin part with pins 3.81 mm above and below its origin, power
symbols with one pin on the origin, a net tie with pins 2.54 mm left and right. ``tests/test_sheet_style.py`` loads a project
made of them in kicad-cli and compares the nets."""

from __future__ import annotations

from itertools import pairwise
from pathlib import Path

from kicad_tools.sexp import parse_string

from boardproof import write_layer
from boardproof.toolsets import project as project_toolset

FONT = "(effects (font (size 1.27 1.27)))"
HIDDEN = "(effects (font (size 1.27 1.27)) (hide yes))"


def _pin(number: str, x: float, y: float, angle: int, kind: str = "passive", length: float = 1.27, extra: str = "") -> str:
    return (f'(pin {kind} line (at {x} {y} {angle}) (length {length}) {extra} (name "~" {FONT}) (number "{number}" {FONT}))')


def _lib(name: str, body: str, pins: str, head: str = "") -> str:
    base = name.split(":")[-1]
    return (f'(symbol "{name}" {head} (pin_numbers (hide yes)) (pin_names (offset 0) (hide yes)) (in_bom yes) (on_board yes) '
            f'(symbol "{base}_0_1" {body}) (symbol "{base}_1_1" {pins}))')


def _box(x: float, y: float) -> str:
    return f"(rectangle (start {-x} {-y}) (end {x} {y}) (stroke (width 0.254) (type default)) (fill (type none)))"


LIBS = {
    "Device:R": _lib("Device:R", _box(1.016, 2.54), _pin("1", 0, 3.81, 270) + _pin("2", 0, -3.81, 90)),
    "Device:NetTie_2": _lib("Device:NetTie_2", _box(1.27, 0.5), _pin("1", -2.54, 0, 0) + _pin("2", 2.54, 0, 180)),
    "power:GND": _lib("power:GND", _box(1.27, 0.2), _pin("1", 0, 0, 270, "power_in", 0), "(power)"),
    "power:GNDA": _lib("power:GNDA", _box(1.27, 0.2), _pin("1", 0, 0, 270, "power_in", 0), "(power)"),
    "power:+5V": _lib("power:+5V", _box(0.7, 0.2), _pin("1", 0, 0, 90, "power_in", 0), "(power)"),
    "power:PWR_FLAG": _lib("power:PWR_FLAG", _box(0.7, 0.2), _pin("1", 0, 0, 90, "power_out", 0), "(power)"),
}

_SUPPLIED = _pin("1", 0, 3.81, 270) + _pin("2", 0, -3.81, 90)
LIBS |= {
    "power:LOCAL": _lib("power:LOCAL", _box(0.7, 0.2), _pin("1", 0, 0, 90, "power_in", 0), "(power local)"),
    # a part with an invisible supply pin named +5V, 7.62 mm right of its origin, that has an alternate function
    "Device:U": _lib("Device:U", _box(1.016, 2.54), _SUPPLIED + _pin("3", 7.62, 0, 180, "power_in", extra="(hide yes)").replace('(name "~"', '(name "+5V"')
                     .replace(f'(number "3" {FONT})', f'(number "3" {FONT}) (alternate "ALT" passive line)')),
}

FIELDS = {"Footprint": "Resistor_SMD:R_0603_1608Metric", "Datasheet": "https://example.com/r.pdf", "Source": "KiCad 10.0.9",
          "License": "CC-BY-SA 4.0", "LCSC": "C25804"}


def uid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


class Sheet:
    """One sheet. ``path``: the instance path of its use (or uses); the root's is ``/<its uuid>``."""

    def __init__(self, number: int = 1, paper: str = '(paper "A4")', paths: list[str] | None = None) -> None:
        self.number, self.paper = number, paper
        self.uuid = uid(number * 1000)
        self.paths = paths or [f"/{self.uuid}"]
        self.items: list[str] = []
        self.libs: dict[str, str] = {}
        self._next = number * 1000

    def _id(self) -> str:
        self._next += 1
        return uid(self._next)

    def raw(self, text: str) -> str:
        """An item given as text with ``@UUID@`` where its uuid goes; the uuid."""
        ident = self._id()
        self.items.append(text.replace("@UUID@", f'(uuid "{ident}")'))
        return ident

    def symbol(self, lib: str, ref: str | list[str], x: float, y: float, *, value: str = "", fields: dict[str, str | None] | None = None,
               angle: int = 0, flags: str = "(in_bom yes) (on_board yes) (dnp no)", unit: int = 1, embed: bool = True, show: str = "", extra: str = "",
               instances: str | None = None) -> str:
        if embed:
            self.libs[lib] = LIBS[lib]
        refs = [ref] * len(self.paths) if isinstance(ref, str) else ref
        power = lib.startswith("power:")
        props = {} if power else {**FIELDS, **(fields or {})}
        value = value or (lib.split(":")[1] if power else "10k")
        body = f'(property "Reference" "{refs[0]}" (at {x + 5} {y - 1.5} 0) {HIDDEN if power else FONT})'
        body += f'(property "Value" "{value}" (at {x + 5} {y + 1.5} 0) {HIDDEN})'
        for name, text in props.items():
            if text is not None:
                body += f'(property "{name}" "{text}" (at {x} {y} 0) {FONT if name == show else HIDDEN})'
        if instances is None:
            instances = "".join(f'(path "{p}" (reference "{r}") (unit {unit}))' for p, r in zip(self.paths, refs, strict=True))
        return self.raw(f'(symbol (lib_id "{lib}") (at {x} {y} {angle}) (unit {unit}) (exclude_from_sim no) {flags} @UUID@ {body} {extra} '
                        f'(instances (project "demo" {instances})))')

    def wire(self, *points: tuple[float, float]) -> list[str]:
        return [self.raw(f"(wire (pts (xy {a[0]} {a[1]}) (xy {b[0]} {b[1]})) (stroke (width 0) (type default)) @UUID@)")
                for a, b in pairwise(points)]

    def junction(self, x: float, y: float) -> str:
        return self.raw(f"(junction (at {x} {y}) (diameter 0) (color 0 0 0 0) @UUID@)")

    def label(self, text: str, x: float, y: float, kind: str = "label", angle: int = 0, size: float = 1.27) -> str:
        shape = "" if kind == "label" else "(shape input)"
        return self.raw(f'({kind} "{text}" {shape} (at {x} {y} {angle}) (effects (font (size {size} {size})) (justify left bottom)) @UUID@)')

    def text(self, text: str, x: float, y: float, size: float = 1.27) -> str:
        text = text.replace("\n", "\\n")
        return self.raw(f'(text "{text}" (exclude_from_sim no) (at {x} {y} 0) (effects (font (size {size} {size})) (justify left bottom)) @UUID@)')

    def text_box(self, text: str, x: float, y: float, w: float, h: float, size: float = 1.27) -> str:
        text = text.replace("\n", "\\n")
        return self.raw(f'(text_box "{text}" (exclude_from_sim no) (at {x} {y} 0) (size {w} {h}) (margins 1 1 1 1) (stroke (width 0) (type default)) '
                        f'(fill (type none)) (effects (font (size {size} {size})) (justify left top)) @UUID@)')

    def child(self, name: str, file: str, x: float, y: float, w: float = 20, h: float = 20, pins: dict[str, tuple[float, float]] | None = None) -> str:
        """A hierarchical sheet symbol; its uuid (the child's instance path is this sheet's path, a slash and the uuid)."""
        body = "".join(f'(pin "{p}" input (at {px} {py} 180) {FONT} (uuid "{self._id()}"))' for p, (px, py) in (pins or {}).items())
        return self.raw(f'(sheet (at {x} {y}) (size {w} {h}) (stroke (width 0.1) (type solid)) (fill (color 0 0 0 0)) @UUID@ '
                        f'(property "Sheetname" "{name}" (at {x} {y - 0.7} 0) (effects (font (size 1.27 1.27)) (justify left bottom))) '
                        f'(property "Sheetfile" "{file}" (at {x} {y + h + 0.6} 0) (effects (font (size 1.27 1.27)) (justify left top))) {body})')

    def save(self, path: Path, *, broken: bool = False) -> Path:
        """Write the sheet; ``write_layer.save`` also has kicad-cli load it, so a fixture is a sheet KiCad reads. ``broken``: one
        that KiCad need not read (a child sheet that is missing, a malformed token), written without that check."""
        text = (f'(kicad_sch (version 20260306) (generator "eeschema") (generator_version "10.0") (uuid "{self.uuid}") {self.paper} '
                f'(lib_symbols {" ".join(self.libs.values())}) {" ".join(self.items)})')
        if broken:
            write_layer.save_bytes(parse_string(text).to_string().encode("utf-8"), path, verify=lambda tmp: None)
        else:
            write_layer.save(parse_string(text), path)
        return path


def project(tmp_path: Path) -> Path:
    """An empty project ``demo``; the path of its root sheet."""
    return Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])
