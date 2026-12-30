"""Show the GND pour in the pictures of an already built page (the pictures of pictures.py leave it out).

    python pour.py <given project> <runs folder> <old page.html> <new page.html>

The runs published pictures and no board, so each board's pour is made again: the copper is read from its
whole-board pictures (10 px per mm), a moved part (check.json says how far, not which way) is found by the
holes and rings of its pads, the copper on the back that no chain of copper joins to a GND pad's net is told
apart from the GND copper, and KiCad's own zone filler (pour_fill.py, system python) fills the given board's
pour round it. That is a reconstruction to within about a pixel, not the run's own filled polygons; `measure`
tells how far off it is on a board whose real pour is known. It refuses a board where a part cannot be
placed, a piece of copper touches GND and another net, a piece of back copper has no known net, or the GND
pads do not all come out joined (the run's DRC found nothing unconnected, so they are).

Pairs, sides, order and picture names are the old page's; only the pictures change. The same for every board.
"""

from __future__ import annotations

import base64
import io
import json
import math
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw
from scipy import ndimage

import page
import pictures

KIT = Path(__file__).resolve().parent
UP = 2  # the whole-board picture, enlarged to 20 px per mm
PPM = pictures.PX_PER_MM["whole"] * UP
TINT = np.array((208, 224, 246), float)
MARK = (30, 30, 30)
SPREAD_LIMIT_MM = 0.3  # a moved part whose place is less certain than this is refused
NOTE = ("<p>The pale area on the back is a ground pour. Pads with the small cross are ground pads: where no track "
        "leads to one, the pour joins it, so it needs none. The pour was drawn in afterwards from the pictures, so its "
        "edge may be off by a hair.</p>")


def coverage(image: Image.Image, side: str) -> np.ndarray:
    """How much of each pixel is copper, by its colour: front red, back blue; white, grey and black have none."""
    a = np.asarray(image.convert("RGB"), float)
    red, blue = a[..., 0], a[..., 2]
    return np.clip((blue - red) / 119.0 if side == "back" else (red - blue) / 148.0, 0, 1)


def enlarged(png: Path, side: str) -> np.ndarray:
    image = Image.open(png).convert("RGB")
    return coverage(image.resize((image.width * UP, image.height * UP), Image.BILINEAR), side)


def index(points: np.ndarray) -> np.ndarray:
    """Board mm (n, 2) to (row, column) of the enlarged whole-board picture."""
    return np.stack([(points[:, 1] - pictures.ORIGIN[1]) * PPM - 0.5, (points[:, 0] - pictures.ORIGIN[0]) * PPM - 0.5])


def disk(radius: float, inner: float = 0.0, step: float = 0.04) -> np.ndarray:
    line = np.arange(-radius, radius + step, step)
    xy = np.array([(x, y) for x in line for y in line if inner <= math.hypot(x, y) <= radius])
    return xy if len(xy) else np.zeros((1, 2))


def extent(pad: dict) -> float:
    outline = np.array(pad["outline"])
    return float(min(outline.max(0) - outline.min(0)))


def samples(pad: dict) -> tuple[np.ndarray, np.ndarray | None]:
    """(points that are copper, points that are a hole) round the pad's centre."""
    drill = min(pad["drill"])
    if drill <= 0:
        return disk(extent(pad) * 0.3), None
    return disk(max(extent(pad) / 2 - 0.08, drill / 2 + 0.12), drill / 2 + 0.08), disk(drill / 2 * 0.7)


def candidates(ref: str, mm: float, pads: list[dict], sides: dict[str, np.ndarray]) -> list[tuple[list[float], float]]:
    """Where a part moved by `mm` may have gone: the directions in which its pads' rings are copper and their
    holes are not, each group of such directions as (offset, spread in mm)."""
    own = [p for p in pads if p["ref"] == ref]
    angles = np.arange(0, 360, 0.25)
    offsets = mm * np.stack([np.cos(np.radians(angles)), np.sin(np.radians(angles))], axis=1)
    score = np.zeros(len(angles))
    for pad in own:
        copper, hole = samples(pad)
        for side, cov in sides.items():
            if not pad[side]:
                continue
            for points, sign in ((copper, 1), (hole, -1)):
                if points is None:
                    continue
                at = (offsets[:, None, :] + points[None, :, :] + np.array(pad["at"])).reshape(-1, 2)
                got = ndimage.map_coordinates(cov, index(at), order=1).reshape(len(angles), len(points))
                score += sign * got.mean(1)
    good = offsets[score >= score.max() - 0.01 * len(own)]
    found = []
    while len(good):
        near = np.hypot(*(good - good[0]).T) <= max(SPREAD_LIMIT_MM, mm / 2)
        best = good[near].mean(0)
        best *= mm / max(float(np.hypot(*best)), 1e-9)
        found.append(([float(best[0]), float(best[1])], float(np.hypot(*(good[near] - best).T).max())))
        good = good[~near]
    return found


def placed(moved: dict, pads: list[dict], sides: dict[str, np.ndarray]) -> tuple[dict, dict]:
    """(offset, spread) per moved part. Of several places that fit a part's pads, those are dropped where one
    of its pads would overlap a pad of another part whose place is known (the run's DRC passed); refused unless
    exactly one is left and it is sharp."""
    open_ = {ref: candidates(ref, how["mm"], pads, sides) for ref, how in moved.items()}
    moves, spreads = {}, {}

    def overlaps(ref, offset):
        for a in (p for p in pads if p["ref"] == ref):
            for b in pads:
                if b["ref"] == ref or b["ref"] in open_:
                    continue
                dx, dy = moves.get(b["ref"], (0, 0))
                if math.dist((a["at"][0] + offset[0], a["at"][1] + offset[1]), (b["at"][0] + dx, b["at"][1] + dy)) \
                        < (extent(a) + extent(b)) / 2:
                    return True
        return False

    while open_:
        settled = None
        for ref, found in open_.items():
            fits = [f for f in found if not overlaps(ref, f[0])]
            if len(fits) == 1 and fits[0][1] <= SPREAD_LIMIT_MM:
                settled = ref
                moves[ref], spreads[ref] = fits[0]
                break
        if settled is None:
            sys.exit(f"pour: the place of {sorted(open_)} is not clear from the pictures: data missing")
        del open_[settled]
    return moves, spreads


def labels_at(labelled: np.ndarray, points: np.ndarray) -> list[int]:
    got = ndimage.map_coordinates(labelled, index(points), order=0)
    return [int(v) for v in np.unique(got) if v]


def nets_of_copper(pads: list[dict], masks: dict[str, np.ndarray]) -> tuple[dict, dict]:
    """(labelled copper per side, {(side, label): the group it is joined in}); groups are joined by pads and by
    vias (a small hole in copper on both sides that no pad has)."""
    labelled = {side: ndimage.label(mask)[0] for side, mask in masks.items()}
    parent: dict = {}

    def root(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for number, pad in enumerate(pads):
        copper, _hole = samples(pad)
        for side in ("front", "back"):
            if pad[side]:
                for label in labels_at(labelled[side], copper + pad["at"]):
                    parent[root((side, label))] = root(("pad", number))
    holes = {side: ndimage.label(ndimage.binary_fill_holes(m) & ~m)[0] for side, m in masks.items()}
    for found in ndimage.find_objects(holes["back"]):
        rows, cols = found
        if max(rows.stop - rows.start, cols.stop - cols.start) > 1.2 * PPM:
            continue
        x = pictures.ORIGIN[0] + (cols.start + cols.stop) / 2 / PPM
        y = pictures.ORIGIN[1] + (rows.start + rows.stop) / 2 / PPM
        if any(math.dist((x, y), p["at"]) < extent(p) / 2 for p in pads):
            continue
        ring = disk(0.75, 0.1) + (x, y)
        front, back = labels_at(labelled["front"], ring), labels_at(labelled["back"], ring)
        if len(front) == 1 and len(back) == 1 and labels_at(holes["front"], np.array([[x, y]])):
            parent[root(("front", front[0]))] = root(("back", back[0]))  # a via
    groups = {(side, label): root((side, label)) for side in labelled for label in range(1, labelled[side].max() + 1)}
    groups |= {("pad", number): root(("pad", number)) for number in range(len(pads))}
    return labelled, groups


def rects(mask: np.ndarray) -> list[list[float]]:
    """The set pixels as rectangles in board mm: runs of a row, joined over the rows that have the same run."""
    open_: dict = {}
    done = []
    for row in range(mask.shape[0] + 1):
        line = np.zeros(mask.shape[1] + 2, bool)
        if row < mask.shape[0]:
            line[1:-1] = mask[row]
        edges = np.flatnonzero(line[1:] != line[:-1])
        runs = set(zip(edges[::2].tolist(), edges[1::2].tolist(), strict=True))
        for run in list(open_):
            if run not in runs:
                done.append((run[0], open_.pop(run), run[1], row))
        for run in runs:
            open_.setdefault(run, row)
    x0, y0 = pictures.ORIGIN
    return [[x0 + a / PPM, y0 + b / PPM, x0 + c / PPM, y0 + d / PPM] for a, b, c, d in done]


def kicad(given: Path, moves: dict, copper: dict | None) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        job, out = Path(tmp) / "job.json", Path(tmp) / "out.json"
        job.write_text(json.dumps({"board": str(given / "pic_programmer.kicad_pcb"), "moves": moves, "copper": copper}),
                       encoding="utf-8")
        subprocess.run(["/usr/bin/python3", "-I", str(KIT / "pour_fill.py"), str(job), str(out)], check=True,
                       capture_output=True, timeout=600)
        return json.loads(out.read_text(encoding="utf-8"))


def raster(polygons: list[dict], origin: tuple, scale: float, size: tuple[int, int], sharp: int = 4) -> np.ndarray:
    """How much of each pixel the filled polygons cover."""
    image = Image.new("L", (size[0] * sharp, size[1] * sharp), 0)
    draw = ImageDraw.Draw(image)

    def at(chain):
        return [((x - origin[0]) * scale * sharp, (y - origin[1]) * scale * sharp) for x, y in chain]

    for polygon in polygons:
        draw.polygon(at(polygon["outline"]), fill=255)
        for hole in polygon["holes"]:
            draw.polygon(at(hole), fill=0)
    return np.asarray(image.resize(size, Image.BOX), float) / 255


def reconstruct(given: Path, folder: Path, moved: dict) -> dict:
    """The board of the pictures in `folder` with its pour, as far as the pictures tell it; see the module."""
    sides = {side: enlarged(folder / f"whole-{side}.png", side) for side in ("front", "back")}
    pads = kicad(given, {}, None)["pads"]
    if turned := [ref for ref, how in moved.items() if how["turned"]]:
        sys.exit(f"pour: {turned} were turned; their places cannot be found: data missing")
    moves, spreads = placed(moved, pads, sides)
    for pad in pads:
        dx, dy = moves.get(pad["ref"], (0, 0))
        pad["at"] = [pad["at"][0] + dx, pad["at"][1] + dy]
        pad["outline"] = [[x + dx, y + dy] for x, y in pad["outline"]]
    masks = {side: cov >= 0.5 for side, cov in sides.items()}
    for side in masks:  # every pad must be seen where it is put
        for pad in pads:
            copper, _hole = samples(pad)
            if pad[side] and ndimage.map_coordinates(sides[side], index(copper + pad["at"]), order=1).mean() < 0.6:
                sys.exit(f"pour: pad {pad['ref']} {pad['number']} is not where it is expected on the {side}")
    labelled, groups = nets_of_copper(pads, masks)
    nets: dict = {}
    for number, pad in enumerate(pads):
        nets.setdefault(groups[("pad", number)], set()).add(pad["net"])
    mixed = [n for n in nets.values() if "GND" in n and len(n) > 1]
    if mixed:
        sys.exit(f"pour: copper that joins GND and another net: {mixed[:3]}")
    kinds = {}
    for label in range(1, labelled["back"].max() + 1):
        found = nets.get(groups[("back", label)])
        size = int((labelled["back"] == label).sum())
        if found is None and size > 0.05 * PPM * PPM:
            sys.exit(f"pour: {size} px of back copper that no pad's net reaches: its net is not known")
        kinds[label] = "gnd" if found == {"GND"} else "other"
    gnd = np.isin(labelled["back"], [k for k, v in kinds.items() if v == "gnd"])
    copper = {"gnd": rects(gnd), "other": rects(masks["back"] & ~gnd)}
    result = kicad(given, moves, copper)

    # the run's DRC found nothing unconnected: with the pour, all GND pads must be one piece of copper
    size = (masks["back"].shape[1], masks["back"].shape[0])
    fill = raster(result["fill"], pictures.ORIGIN, PPM, size) >= 0.5
    back = ndimage.label(ndimage.binary_dilation(fill, iterations=1) | gnd)[0]
    joined: dict = {}

    def root(x):
        while joined.setdefault(x, x) != x:
            joined[x] = joined[joined[x]]
            x = joined[x]
        return x

    for number, pad in enumerate(pads):
        if pad["net"] != "GND":
            continue
        copper_points = disk(extent(pad) / 2 + 0.1) + pad["at"]
        for label in labels_at(back, copper_points):
            joined[root(("pour", label))] = root(("pad", number))
        for label in labels_at(labelled["front"], samples(pad)[0] + pad["at"]):
            joined[root(("front", label))] = root(("pad", number))
    apart = {root(("pad", n)) for n, p in enumerate(pads) if p["net"] == "GND"}
    if len(apart) != 1:
        sys.exit(f"pour: the GND pads come out in {len(apart)} pieces: the reconstruction is not right")
    return {"fill": result["fill"], "pads": pads, "moves": moves, "spreads": spreads}


def drawn(png: Path, key: str, board: dict) -> Image.Image:
    """One picture with the pour (on the back) under its copper and a cross on every GND pad."""
    image = Image.open(png).convert("RGB")
    place_name, side = key.split("-")
    scale = pictures.PX_PER_MM[place_name]
    origin = pictures.ORIGIN if place_name == "whole" else pictures.PLACES[place_name][:2]
    pixels = np.asarray(image, float)
    if side == "back":
        alpha = raster(board["fill"], origin, scale, image.size) * (1 - coverage(image, "back"))
        pixels = pixels * (1 - alpha[..., None] * (1 - TINT / 255))
    out = Image.fromarray(np.rint(pixels).astype(np.uint8))
    sharp = 4
    marks = Image.new("L", (image.width * sharp, image.height * sharp), 0)
    draw = ImageDraw.Draw(marks)
    for pad in board["pads"]:
        if pad["net"] != "GND" or not pad[side]:
            continue
        x, y = ((pad["at"][i] - origin[i]) * scale * sharp for i in (0, 1))
        drill = min(pad["drill"])
        arm = (drill / 2 if drill > 0 else extent(pad) * 0.3) * 0.95 * scale * sharp
        width = max(round(0.14 * scale * sharp), 1)
        colour = 255
        draw.line([(x - arm, y), (x + arm, y)], fill=colour, width=width)
        draw.line([(x, y - arm), (x, y + arm)], fill=colour, width=width)
    out.paste(Image.new("RGB", out.size, MARK), (0, 0), marks.resize(out.size, Image.BOX))
    return out


def encoded(image: Image.Image) -> str:
    buffer = io.BytesIO()
    image.save(buffer, "PNG", optimize=True)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def data_of(html: str) -> dict:
    return json.JSONDecoder().raw_decode(html[html.index("const DATA = ") + len("const DATA = "):])[0]


def main(given: Path, runs: Path, old: Path, new: Path) -> None:
    data = data_of(old.read_text(encoding="utf-8"))
    by_picture = {}  # which run folder a picture name shows: the one whose pictures are its bytes
    for folder in sorted(runs.iterdir()):
        own = page.encoded(folder / "pictures")
        for name, shown in data["pictures"].items():
            if name != "before" and shown == own:
                by_picture.setdefault(name, []).append(folder)
    names = [n for n in data["pictures"] if n != "before"]
    if sorted(by_picture) != sorted(names):
        sys.exit("pour: not every picture of the old page is one of these runs")
    first = sorted(runs.iterdir())[0]
    for name in ["before", *names]:
        folder = first / "before" if name == "before" else by_picture[name][0] / "pictures"
        moved = {} if name == "before" else json.loads(
            (by_picture[name][0] / "check.json").read_text(encoding="utf-8"))["figures"]["moved"]
        board = reconstruct(given, folder, moved)
        data["pictures"][name] = {key: encoded(drawn(folder / f"{key}.png", key, board)) for key in page.PICTURES}
        print(f"pour: {name}: {len(board['moves'])} parts placed, spread at most "
              f"{max(board['spreads'].values(), default=0):.2f} mm", flush=True)
    new.write_text(page.PAGE.replace("__NOTE__", NOTE).replace("__DATA__", json.dumps(data)), encoding="utf-8")


if __name__ == "__main__":
    main(*(Path(a).resolve() for a in sys.argv[1:5]))
