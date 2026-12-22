"""Check and fix footprints against the library's footprint style."""

from __future__ import annotations

import argparse
import fnmatch
import math
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import preview
from .config import FootprintStyle, get_config
from .footprint_model import Box, Marker, Pad, Pin1Marker, TextRole
from .kicad_files import (
    COURTYARD,
    FABRICATION,
    Footprint,
    LegacyFootprintError,
    is_legacy_footprint,
)
from .symbol_model import Point, natural_number_key

ARROW_LENGTH = 0.33
ARROW_WIDTH = 0.48
DOT_RADIUS = 0.15
MARKER_STROKE_WIDTH = 0.12
SILK_TO_COPPER = 0.2
MARKED_PAD_COUNT = 3
FAB_TEXT_STEP = 0.05
FAB_TEXT_CHARACTERS = 4
FAB_TEXT_ACROSS_RATIO = 0.5
SIZE_TOLERANCE = 1e-6
_AXES = (Point(0, -1), Point(1, 0), Point(0, 1), Point(-1, 0))


@dataclass(frozen=True)
class TextTarget:
    """The size and thickness a text role must have; None leaves thickness unchecked."""

    size: float
    thickness: float | None


def pin_one(pads: list[Pad]) -> Pad | None:
    """Return pad 1, else pad A1, else the first pad in number order; None without pads."""
    by_number = {pad.number: pad for pad in pads}
    for number in ("1", "A1"):
        if number in by_number:
            return by_number[number]
    return min(pads, key=lambda pad: natural_number_key(pad.number), default=None)


def needs_marker(pads: list[Pad]) -> bool:
    """Return whether a footprint with ``pads`` must mark pin 1."""
    return len({pad.number for pad in pads}) >= MARKED_PAD_COUNT


def fab_reference_size(body: Box | None, angle: float, text_size: float) -> float:
    """Return the ``${REFERENCE}`` size that fits inside ``body``, at most ``text_size``.

    ``angle`` is the text angle in degrees.
    """
    size = text_size
    if body is not None:
        along, across = (body.width, body.height) if angle % 180 == 0 else (body.height, body.width)
        size = min(size, across * FAB_TEXT_ACROSS_RATIO, along / FAB_TEXT_CHARACTERS)
    steps = max(1, math.floor(size / FAB_TEXT_STEP + SIZE_TOLERANCE))
    return round(min(text_size, steps * FAB_TEXT_STEP), 2)


def text_targets(footprint: Footprint, style: FootprintStyle) -> dict[TextRole, TextTarget]:
    """Return the size each text role must have under ``style``; empty if text is unchecked."""
    if style.text_size is None:
        return {}
    ratio = None if style.text_thickness is None else style.text_thickness / style.text_size
    fab_texts = [text for text in footprint.texts() if text.role is TextRole.FAB_REFERENCE]
    angle = fab_texts[0].angle if fab_texts else 0.0
    fab_size = fab_reference_size(body_outline(footprint), angle, style.text_size)
    full = TextTarget(style.text_size, style.text_thickness)
    return {
        TextRole.REFERENCE: full,
        TextRole.VALUE: full,
        TextRole.FAB_REFERENCE: TextTarget(
            fab_size, None if ratio is None else round(fab_size * ratio, 2)
        ),
    }


def body_outline(footprint: Footprint) -> Box | None:
    """Return the body outline: the fabrication drawing, else the courtyard, else None.

    An outline counts only if it holds the center of the pads.
    """
    pads = footprint.pads()
    center = Box.around([pad.box.center for pad in pads]).center if pads else Point(0, 0)
    for layer in (FABRICATION, COURTYARD):
        box = footprint.outline(layer)
        if box is not None and box.distance_to(center) == 0:
            return box
    return None


def marker_shape(pads: list[Pad], kind: Pin1Marker) -> list[Point]:
    """Return a pin-1 marker for ``pads``: the triangle corners, or the dot center.

    ``pads`` holds a pin 1. The arrow sits outside pad 1 on the side away from pad 2 where
    it clears all copper, with its tip toward pad 1.
    """
    first = pin_one(pads)
    if first is None:
        raise ValueError("a footprint without pads has no pin 1")
    obstacles = [pad.box.inflated(SILK_TO_COPPER - SIZE_TOLERANCE) for pad in pads]
    candidates = [
        _shape_at(first.box, direction, lateral, kind)
        for direction in _preferred_directions(pads, first)
        for lateral in _laterals(first.box, direction, pads)
    ]
    for shape in candidates:
        if not any(_marker_box(shape, kind).overlaps(box) for box in obstacles):
            return shape
    return candidates[0]


def check_footprint(footprint: Footprint, style: FootprintStyle) -> list[str]:
    """Return the ways ``footprint`` breaks ``style``."""
    problems: list[str] = []
    targets = text_targets(footprint, style)
    texts = footprint.texts()
    for role, target in targets.items():
        matching = [text for text in texts if text.role is role]
        if not matching:
            problems.append(f"no {role} text")
        for text in matching:
            if not _text_matches(text.size, text.thickness, target):
                problems.append(
                    f"{role} text is {_size_label(text.size, text.thickness)},"
                    f" want {_size_label((target.size, target.size), target.thickness)}"
                )
    if style.pin1_marker is not None:
        problems += _marker_problems(footprint, style.pin1_marker)
    return problems


def fix_footprint(footprint: Footprint, style: FootprintStyle) -> list[str]:
    """Edit ``footprint`` to follow ``style`` and return what changed."""
    changes: list[str] = []
    targets = text_targets(footprint, style)
    texts = footprint.texts()
    for role, target in targets.items():
        matching = [text for text in texts if text.role is role]
        if not matching and role is TextRole.FAB_REFERENCE:
            body = body_outline(footprint)
            footprint.add_fab_reference(
                body.center if body else Point(0, 0), target.size, target.thickness
            )
            changes.append(f"added {role} text")
        elif any(not _text_matches(text.size, text.thickness, target) for text in matching):
            footprint.set_text_size(role, target.size, target.thickness)
            changes.append(f"{role} text set to {target.size} mm")
    if style.pin1_marker is not None and _marker_problems(footprint, style.pin1_marker):
        changes.append(_fix_marker(footprint, style.pin1_marker))
    return changes


def resave_footprint(path: Path) -> None:
    """Rewrite the footprint at ``path`` as KiCad saves it, upgrading a legacy file.

    # Raises
    subprocess.CalledProcessError if kicad-cli fails; FileNotFoundError without kicad-cli.
    """
    with tempfile.TemporaryDirectory() as scratch:
        source = Path(scratch) / "source.pretty"
        output = Path(scratch) / "output.pretty"
        source.mkdir()
        shutil.copy(path, source / path.name)
        subprocess.run(
            ["kicad-cli", "fp", "upgrade", "--force", "-o", str(output), str(source)],
            check=True,
            capture_output=True,
        )
        (upgraded,) = output.glob("*.kicad_mod")
        shutil.copy(upgraded, path)


def footprint_files(paths: list[Path], style: FootprintStyle) -> list[Path]:
    """Return the ``.kicad_mod`` files named by ``paths``, or all library footprints.

    Files found by searching a directory skip the ``style.exclude`` patterns; files
    named directly are always kept.
    """
    root = get_config().footprint_path
    if not paths:
        paths = [root]
    found: list[Path] = []
    for path in paths:
        if path.is_file():
            found.append(path)
            continue
        for candidate in sorted(path.rglob("*.kicad_mod")):
            relative = _relative_name(candidate, root)
            if not any(fnmatch.fnmatch(relative, pattern) for pattern in style.exclude):
                found.append(candidate)
    return found


def main(argv: list[str] | None = None) -> int:
    """Run ``partsmith fp`` and return its exit code."""
    parser = argparse.ArgumentParser(
        prog="partsmith fp",
        description="Check or fix footprints against [tool.partsmith.footprint].",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for command, summary in (
        ("check", "report footprints that break the footprint style"),
        ("fix", "upgrade legacy files, then resize text and redraw pin-1 markers"),
    ):
        commands.add_parser(command, help=summary).add_argument(
            "paths", nargs="*", type=Path, help="footprints or .pretty directories"
        )
    render_parser = commands.add_parser("render", help="render a footprint to PNG")
    render_parser.add_argument("footprint", type=Path)
    render_parser.add_argument("-o", "--output", type=Path, required=True)
    args = parser.parse_args(argv)

    if args.command == "render":
        return _render(args.footprint, args.output)
    style = get_config().footprint_style
    if not style.any_rule:
        print("partsmith.toml sets no [tool.partsmith.footprint] rules", file=sys.stderr)
    files = footprint_files(args.paths, style)
    failed = 0
    for path in files:
        if args.command == "fix":
            lines = _fix_file(path, style)
        else:
            lines = _check_file(path, style)
            failed += bool(lines)
        for line in lines:
            print(f"{_relative_name(path, get_config().repo_root)}: {line}")
    if args.command == "check":
        print(f"{len(files) - failed}/{len(files)} footprints pass", file=sys.stderr)
    return 1 if failed else 0


def _check_file(path: Path, style: FootprintStyle) -> list[str]:
    try:
        footprint = Footprint.load(path)
    except LegacyFootprintError:
        return ["legacy (module ...) format; run partsmith fp fix to upgrade it"]
    return [f"askiff: {warning}" for warning in footprint.warnings] + check_footprint(
        footprint, style
    )


def _fix_file(path: Path, style: FootprintStyle) -> list[str]:
    changes: list[str] = []
    if is_legacy_footprint(path):
        resave_footprint(path)
        changes.append("upgraded from the legacy format")
    footprint = Footprint.load(path)
    edits = fix_footprint(footprint, style)
    if edits:
        footprint.save()
        resave_footprint(path)
    return changes + edits


def _render(path: Path, output: Path) -> int:
    with tempfile.TemporaryDirectory() as cache:
        png = preview.render_footprint_png(path.parent, path.stem, Path(cache))
        if png is None:
            print(f"Error: could not render {path}", file=sys.stderr)
            return 1
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(png, output)
    print(f"wrote {output}")
    return 0


def pin_one_markers(footprint: Footprint) -> list[Marker]:
    """Return the silkscreen markers that count as pin-1 markers.

    Filled triangles and dots always count; a hollow triangle counts only when it points
    at pad 1, so connector artwork stays out.
    """
    pads = footprint.pads()
    first = pin_one(pads)
    return [
        marker
        for marker in footprint.markers()
        if marker.filled
        or marker.kind is Pin1Marker.DOT
        or (first is not None and marked_pad(pads, marker) == first)
    ]


def marked_pad(pads: list[Pad], marker: Marker) -> Pad | None:
    """Return the pad that ``marker`` marks.

    An arrow marks the first pad its tip points at; a dot, or an arrow that points at
    no pad, marks the nearest pad.
    """
    if len(marker.corners) == 3:
        tip, direction = _arrow_axis(marker.corners)
        hits = [
            (distance, index)
            for index, pad in enumerate(pads)
            if (distance := _ray_distance(tip, direction, pad.box)) is not None
        ]
        if hits:
            return pads[min(hits)[1]]
    return min(pads, key=lambda pad: pad.box.distance_to(marker.box.center), default=None)


def _arrow_axis(corners: tuple[Point, ...]) -> tuple[Point, Point]:
    """Return the tip of a triangle and the unit vector it points along.

    The tip is the corner opposite the side whose length differs most from the others.
    """
    sides = [math.dist(_xy(corners[(i + 1) % 3]), _xy(corners[(i + 2) % 3])) for i in range(3)]
    mean = sum(sides) / 3
    tip_index = max(range(3), key=lambda i: abs(sides[i] - mean))
    tip = corners[tip_index]
    base = [corners[i] for i in range(3) if i != tip_index]
    middle = Point((base[0].x + base[1].x) / 2, (base[0].y + base[1].y) / 2)
    length = math.dist(_xy(tip), _xy(middle)) or 1.0
    return tip, Point((tip.x - middle.x) / length, (tip.y - middle.y) / length)


def _ray_distance(origin: Point, direction: Point, box: Box) -> float | None:
    """Return how far along the ray from ``origin`` it enters ``box``, or None if it misses."""
    near, far = 0.0, math.inf
    for start, step, low, high in (
        (origin.x, direction.x, box.left, box.right),
        (origin.y, direction.y, box.top, box.bottom),
    ):
        if abs(step) < SIZE_TOLERANCE:
            if not low <= start <= high:
                return None
            continue
        enter, leave = sorted(((low - start) / step, (high - start) / step))
        near, far = max(near, enter), min(far, leave)
    return near if near <= far else None


def _xy(point: Point) -> tuple[float, float]:
    return (point.x, point.y)


def _fix_marker(footprint: Footprint, kind: Pin1Marker) -> str:
    """Keep a correct pin-1 marker, remove the rest, and place one if none is left."""
    pads = footprint.pads()
    first = pin_one(pads)
    markers = pin_one_markers(footprint)
    keep = [
        marker
        for marker in markers
        if marker.kind is kind and first is not None and marked_pad(pads, marker) == first
    ]
    doomed = [marker for marker in markers if marker not in keep]
    footprint.remove_markers(doomed)
    removed = ", ".join(sorted({marker.kind for marker in doomed}))
    if keep:
        return f"removed pin-1 {removed}"
    shape = marker_shape(pads, kind)
    if kind is Pin1Marker.ARROW:
        footprint.add_arrow(shape, MARKER_STROKE_WIDTH)
    else:
        footprint.add_dot(shape[0], DOT_RADIUS, MARKER_STROKE_WIDTH)
    return f"placed pin-1 {kind}" + (f" (removed {removed})" if removed else "")


def _marker_problems(footprint: Footprint, kind: Pin1Marker) -> list[str]:
    pads = footprint.pads()
    markers = pin_one_markers(footprint)
    problems = [
        f"pin-1 {marker.kind} on the silkscreen, want an {kind}"
        for marker in markers
        if marker.kind is not kind
    ]
    wanted = [marker for marker in markers if marker.kind is kind]
    if not wanted and (needs_marker(pads) or problems):
        problems.append(f"no pin-1 {kind}")
    first = pin_one(pads)
    for marker in wanted:
        target = marked_pad(pads, marker)
        if first is not None and target is not None and target != first:
            problems.append(f"pin-1 {kind} marks pad {target.number}, not {first.number}")
    return problems


def _text_matches(size: tuple[float, float], thickness: float | None, target: TextTarget) -> bool:
    if any(abs(value - target.size) > SIZE_TOLERANCE for value in size):
        return False
    return target.thickness is None or (
        thickness is not None and abs(thickness - target.thickness) <= SIZE_TOLERANCE
    )


def _size_label(size: tuple[float, float], thickness: float | None) -> str:
    width, height = size
    label = f"{width:g} x {height:g} mm"
    return label if thickness is None else f"{label}, {thickness:g} mm thick"


def _preferred_directions(pads: list[Pad], first: Pad) -> list[Point]:
    """Return the four axes ordered by preference for the side the marker goes on."""
    center = Box.around([pad.box.center for pad in pads]).center
    second = next((pad for pad in pads if pad.number == "2"), None)
    away = second.box.center if second is not None else center
    order = [_axis(first.box.center, away), _axis(first.box.center, center)]
    return list(dict.fromkeys([*order, *_AXES]))


def _axis(origin: Point, away_from: Point) -> Point:
    """Return the axis that points most directly from ``away_from`` to ``origin``."""
    dx, dy = origin.x - away_from.x, origin.y - away_from.y
    if abs(dx) > abs(dy):
        return Point(math.copysign(1, dx), 0)
    return Point(0, math.copysign(1, dy) if dy else -1)


def _laterals(box: Box, direction: Point, pads: list[Pad]) -> list[float]:
    """Return the lateral positions to try: the pad center, then its outer end."""
    center = Box.around([pad.box.center for pad in pads]).center
    if direction.x:
        low, high, middle, body = box.top, box.bottom, box.center.y, center.y
    else:
        low, high, middle, body = box.left, box.right, box.center.x, center.x
    half = ARROW_WIDTH / 2
    outer = low + half if middle <= body else high - half
    return list(dict.fromkeys([middle, outer]))


def _shape_at(box: Box, direction: Point, lateral: float, kind: Pin1Marker) -> list[Point]:
    """Return the marker on the ``direction`` side of ``box``, centered at ``lateral``."""
    gap = SILK_TO_COPPER + MARKER_STROKE_WIDTH / 2
    if direction.x:
        edge = box.right if direction.x > 0 else box.left
        tip = Point(edge + direction.x * gap, lateral)
    else:
        edge = box.bottom if direction.y > 0 else box.top
        tip = Point(lateral, edge + direction.y * gap)
    if kind is Pin1Marker.DOT:
        return [Point(tip.x + direction.x * DOT_RADIUS, tip.y + direction.y * DOT_RADIUS)]
    base = Point(tip.x + direction.x * ARROW_LENGTH, tip.y + direction.y * ARROW_LENGTH)
    half = ARROW_WIDTH / 2
    across = Point(direction.y * half, direction.x * half)
    return [
        _rounded(tip),
        _rounded(Point(base.x + across.x, base.y + across.y)),
        _rounded(Point(base.x - across.x, base.y - across.y)),
    ]


def _marker_box(shape: list[Point], kind: Pin1Marker) -> Box:
    if kind is Pin1Marker.DOT:
        (center,) = shape
        return Box.around([center]).inflated(DOT_RADIUS + MARKER_STROKE_WIDTH / 2)
    return Box.around(shape).inflated(MARKER_STROKE_WIDTH / 2)


def _rounded(point: Point) -> Point:
    return Point(round(point.x, 4), round(point.y, 4))


def _relative_name(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()
