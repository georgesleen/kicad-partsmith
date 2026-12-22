"""Read and write KiCad symbol and footprint files.

This is the only module that imports askiff; the rest of partsmith edits symbols through
it and the value types in ``symbol_model``.
"""

from __future__ import annotations

import copy
import logging
import math
import re
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path

import askiff
from askiff.common import (
    BaseArc,
    BaseCircle,
    BaseLine,
    BasePoly,
    BaseRect,
    Effects,
    Font,
    PinType,
    Position,
    Size,
    Stroke,
    StrokeStyle,
)
from askiff.common_pcb import Layer
from askiff.footprint import FootprintFile, FpProperty
from askiff.fp_pad import Pad as KicadPad
from askiff.gritems import (
    FillStylePCBEnum,
    FillStyleSymBackground,
    FillStyleSymOutline,
    GrCircleFp,
    GrCircleSym,
    GrLineFp,
    GrPolyFp,
    GrRectSym,
    GrShapeFp,
    GrTextFp,
    GrTextSym,
)
from askiff.symbol import Pin as KicadPin
from askiff.symbol import (
    PinAlternative,
    PinName,
    PinNumber,
    PinShape,
    SymbolAspect,
    SymbolDefinition,
    SymbolFile,
    SymProperty,
)

from .footprint_model import Box, FootprintText, Marker, Pad, Pin1Marker, TextRole
from .symbol_model import Alternate, ElectricalType, Field, Pin, Point, Rectangle

TEXT_SIZE = 1.27
KICAD_FIELD_PREFIX = "ki_"
BODY_STROKE_WIDTH = 0.254
_ASKIFF_DIR = askiff.__path__[0]
SILKSCREEN = "F.SilkS"
FABRICATION = "F.Fab"
COURTYARD = "F.CrtYd"
DOT_MAX_RADIUS = 0.5
TRIANGLE_MAX_SIDE = 1.5
DEFAULT_FOOTPRINT_TEXT_SIZE = 1.0
DEFAULT_FOOTPRINT_TEXT_THICKNESS = 0.15
_ASPECT_NAME = re.compile(r"^(?P<symbol>.+)_(?P<unit>\d+)_(?P<style>\d+)$")


class SymbolNotFoundError(KeyError):
    """A symbol name that is not in the library."""


class LegacyFootprintError(ValueError):
    """A footprint in the pre-KiCad-6 ``(module ...)`` format."""


class _AskiffWarnings(logging.Filter):
    """Collects askiff's warnings instead of letting them reach the root logger."""

    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno < logging.ERROR and record.pathname.startswith(_ASKIFF_DIR):
            self.messages.append(record.getMessage().strip())
            return False
        return True


@contextmanager
def _capture_askiff_warnings() -> Generator[list[str]]:
    """Yield the list that askiff's warnings during the block are appended to."""
    collector = _AskiffWarnings()
    root = logging.getLogger()
    root.addFilter(collector)
    try:
        yield collector.messages
    finally:
        root.removeFilter(collector)


class SymbolLibrary:
    """A ``.kicad_sym`` file loaded for editing."""

    def __init__(self, file: SymbolFile, path: Path, warnings: list[str]) -> None:
        self._file = file
        self.path = path
        self.warnings = warnings

    @staticmethod
    def load(path: Path) -> SymbolLibrary:
        """Load the library at ``path``.

        ``warnings`` on the result lists file content that askiff kept but did not model;
        fields read from such content may be wrong.
        """
        with _capture_askiff_warnings() as warnings:
            file = SymbolFile.from_file(path)
        return SymbolLibrary(file, path, sorted(set(warnings)))

    def save(self, path: Path | None = None) -> None:
        """Write the library to ``path``, by default the path it was loaded from."""
        with _capture_askiff_warnings():
            self._file.to_file(path or self.path)

    def names(self) -> list[str]:
        """Return the symbol names in file order."""
        return [symbol.lib_id.name for symbol in self._file.symbols]

    def copy_symbol(self, source: SymbolLibrary, name: str, new_name: str) -> None:
        """Copy symbol ``name`` from ``source`` as ``new_name``, flattening any ``extends``.

        # Raises
        SymbolNotFoundError if ``name`` is missing from ``source``; ValueError if
        ``new_name`` already exists here.
        """
        if new_name in self.names():
            raise ValueError(f"symbol {new_name!r} already exists in {self.path.name}")
        symbol = source._flattened(name)
        _rename(symbol, new_name)
        self._file.symbols.append(symbol)

    def remove_symbol(self, name: str) -> None:
        """Remove symbol ``name``."""
        self._file.symbols.remove(self._symbol(name))

    def fields(self, name: str) -> list[Field]:
        """Return the fields of symbol ``name`` in file order."""
        return [
            Field(prop.name, prop.value, bool(prop.hide)) for prop in self._symbol(name).properties
        ]

    def set_field(self, name: str, field: Field) -> None:
        """Set ``field`` on symbol ``name``; a new field goes before the ``ki_*`` fields."""
        symbol = self._symbol(name)
        for prop in symbol.properties:
            if prop.name == field.name:
                prop.value = field.value
                prop.hide = True if field.hidden else None
                return
        position = next(
            (
                index
                for index, prop in enumerate(symbol.properties)
                if prop.name.startswith(KICAD_FIELD_PREFIX)
                and not field.name.startswith(KICAD_FIELD_PREFIX)
            ),
            len(symbol.properties),
        )
        symbol.properties.insert(
            position,
            SymProperty(
                name=field.name,
                value=field.value,
                position=Position(0, 0, 0),
                hide=True if field.hidden else None,
                effects=_text_effects(),
                show_name=False,
                do_not_autoplace=False,
            ),
        )

    def move_field(self, name: str, field_name: str, at: Point) -> None:
        """Move field ``field_name`` of symbol ``name`` to ``at``, centered and upright.

        # Raises
        KeyError if the symbol has no such field.
        """
        for prop in self._symbol(name).properties:
            if prop.name == field_name:
                prop.position = Position(at.x, at.y, 0)
                if prop.effects is not None:
                    prop.effects.justify = None
                return
        raise KeyError(f"{name} has no field {field_name!r}")

    def remove_field(self, name: str, field_name: str) -> None:
        """Remove field ``field_name`` from symbol ``name`` if present."""
        symbol = self._symbol(name)
        for prop in list(symbol.properties):
            if prop.name == field_name:
                symbol.properties.remove(prop)

    def pins(self, name: str) -> list[Pin]:
        """Return every pin of symbol ``name``, in file order."""
        return [
            _pin_from_kicad(pin, unit)
            for unit, aspect in _aspects_with_units(self._symbol(name))
            for pin in aspect.pins
        ]

    def replace_pins(self, name: str, pins: list[Pin]) -> None:
        """Replace every pin of symbol ``name`` with ``pins``."""
        symbol = self._symbol(name)
        for aspect in symbol.aspects:
            aspect.pins = []
        for pin in pins:
            _aspect(symbol, pin.unit).pins.append(_pin_to_kicad(pin))

    def body(self, name: str) -> Rectangle | None:
        """Return the first rectangle drawn in symbol ``name``, or ``None``."""
        rectangle = self._body_rectangle(name)
        if rectangle is None:
            return None
        return Rectangle(
            Point(rectangle.start.x, rectangle.start.y), Point(rectangle.end.x, rectangle.end.y)
        )

    def set_body(self, name: str, body: Rectangle) -> None:
        """Set the body rectangle of symbol ``name``, drawing one when it has none."""
        rectangle = self._body_rectangle(name)
        if rectangle is None:
            rectangle = GrRectSym(
                stroke=Stroke(width=BODY_STROKE_WIDTH),
                fill=FillStyleSymBackground(),  # type: ignore[abstract]
            )
            _aspect(self._symbol(name), 0).graphic_items.insert(0, rectangle)
        rectangle.start = Position(body.start.x, body.start.y)
        rectangle.end = Position(body.end.x, body.end.y)

    def add_circle(self, name: str, center: Point, radius: float, filled: bool) -> None:
        """Draw a circle in symbol ``name``; ``radius`` is in millimetres."""
        circle = GrCircleSym(
            stroke=Stroke(width=BODY_STROKE_WIDTH),
            center=Position(center.x, center.y),
            radius=radius,
            fill=FillStyleSymOutline() if filled else None,  # type: ignore[abstract]
        )
        _aspect(self._symbol(name), 0).graphic_items.append(circle)

    def add_text(self, name: str, text: str, at: Point) -> None:
        """Write ``text`` centered at ``at`` in symbol ``name``."""
        item = GrTextSym(text=text, position=Position(at.x, at.y, 0), effects=_text_effects())
        _aspect(self._symbol(name), 0).graphic_items.append(item)

    def _symbol(self, name: str) -> SymbolDefinition:
        for symbol in self._file.symbols:
            if symbol.lib_id.name == name:
                return symbol
        raise SymbolNotFoundError(f"no symbol {name!r} in {self.path.name}")

    def _flattened(self, name: str, seen: frozenset[str] = frozenset()) -> SymbolDefinition:
        if name in seen:
            raise ValueError(f"cyclic extends involving {name!r} in {self.path.name}")
        symbol = copy.deepcopy(self._symbol(name))
        if symbol.extends is None:
            return symbol
        parent = self._flattened(symbol.extends, seen | {name})
        _rename(parent, name)
        overrides = {prop.name: prop for prop in symbol.properties}
        for index, prop in enumerate(parent.properties):
            if prop.name in overrides:
                parent.properties[index] = overrides.pop(prop.name)
        parent.properties.extend(overrides.values())
        return parent

    def _body_rectangle(self, name: str) -> GrRectSym | None:
        for _, aspect in _aspects_with_units(self._symbol(name)):
            for item in aspect.graphic_items:
                if isinstance(item, GrRectSym):
                    return item
        return None


def is_legacy_footprint(path: Path) -> bool:
    """Return whether the ``.kicad_mod`` file at ``path`` is in the pre-KiCad-6 format."""
    return path.read_text(encoding="utf-8").lstrip().startswith("(module")


class Footprint:
    """A ``.kicad_mod`` file loaded for editing."""

    def __init__(self, file: FootprintFile, path: Path, warnings: list[str]) -> None:
        self._file = file
        self.path = path
        self.warnings = warnings

    @staticmethod
    def load(path: Path) -> Footprint:
        """Load the footprint at ``path``.

        # Raises
        LegacyFootprintError if the file is in the pre-KiCad-6 format.
        """
        if is_legacy_footprint(path):
            raise LegacyFootprintError(
                f"{path} uses the legacy (module ...) format;"
                f" run: kicad-cli fp upgrade {path.parent}"
            )
        with _capture_askiff_warnings() as warnings:
            file = FootprintFile.from_file(path)
        return Footprint(file, path, sorted(set(warnings)))

    def save(self, path: Path | None = None) -> None:
        """Write the footprint to ``path``, by default the path it was loaded from."""
        with _capture_askiff_warnings():
            self._file.to_file(path or self.path)

    def pads(self) -> list[Pad]:
        """Return the numbered copper pads in file order."""
        return [
            Pad(pad.number, _pad_box(pad))
            for pad in self._file.pads
            if pad.number and str(pad.type) != "np_thru_hole"
        ]

    def outline(self, layer: str) -> Box | None:
        """Return the box around the graphic shapes on ``layer``, or None if it has none."""
        boxes = [
            box
            for item in self._file.graphic_items
            if isinstance(item, GrShapeFp) and str(item.layer) == layer
            if (box := _shape_box(item)) is not None
        ]
        return _union(boxes)

    def texts(self) -> list[FootprintText]:
        """Return the Reference and Value fields and the ``${REFERENCE}`` user texts."""
        found = [
            _footprint_text(TextRole(prop.name), str(prop.layer), prop.position, prop.effects)
            for prop in self._file.properties
            if prop.name in (TextRole.REFERENCE, TextRole.VALUE)
        ]
        found += [
            _footprint_text(TextRole.FAB_REFERENCE, str(item.layer), item.position, item.effects)
            for item in self._fab_references()
        ]
        return found

    def set_text_size(self, role: TextRole, size: float, thickness: float | None) -> None:
        """Set the font size of every text with ``role``; None keeps the thickness."""
        if role is TextRole.FAB_REFERENCE:
            items: list[GrTextFp | FpProperty] = list(self._fab_references())
        else:
            items = [prop for prop in self._file.properties if prop.name == role]
        for item in items:
            if item.effects is None:
                item.effects = _default_footprint_effects()
            effect = item.effects
            effect.font.size = Size(size, size)
            if thickness is not None:
                effect.font.thickness = thickness

    def add_fab_reference(self, at: Point, size: float, thickness: float | None) -> None:
        """Add a ``${REFERENCE}`` text on the fabrication layer."""
        font = Font(size=Size(size, size), thickness=thickness)
        self._file.graphic_items.append(
            GrTextFp(
                text="${REFERENCE}",
                layer=Layer.FAB_F,
                position=Position(at.x, at.y, 0),
                effects=Effects(font=font),
            )
        )

    def markers(self) -> list[Marker]:
        """Return the small triangles and dots on the front silkscreen.

        A triangle is a polygon with three corners or three lines that close one.
        """
        silk = [
            item
            for item in self._file.graphic_items
            if isinstance(item, GrShapeFp) and str(item.layer) == SILKSCREEN
        ]
        found = [marker for item in silk if (marker := _marker(item))]
        return found + _line_triangles([item for item in silk if isinstance(item, GrLineFp)])

    def remove_markers(self, markers: list[Marker]) -> None:
        """Remove the drawing items that form ``markers``."""
        doomed = set().union(*(marker.items for marker in markers))
        self._file.graphic_items = [
            item for item in self._file.graphic_items if str(item.uuid) not in doomed
        ]

    def add_arrow(self, points: list[Point], stroke_width: float) -> None:
        """Add a filled triangle with corners ``points`` on the front silkscreen."""
        self._file.graphic_items.append(
            GrPolyFp(
                pts=[Position(point.x, point.y) for point in points],
                stroke=Stroke(width=stroke_width, style=StrokeStyle.SOLID),
                fill=FillStylePCBEnum.SOLID,
                layer=Layer.SILKS_F,
            )
        )

    def add_dot(self, center: Point, radius: float, stroke_width: float) -> None:
        """Add a filled circle on the front silkscreen."""
        self._file.graphic_items.append(
            GrCircleFp(
                center=Position(center.x, center.y),
                end=Position(center.x + radius, center.y),
                stroke=Stroke(width=stroke_width, style=StrokeStyle.SOLID),
                fill=FillStylePCBEnum.SOLID,
                layer=Layer.SILKS_F,
            )
        )

    def _fab_references(self) -> list[GrTextFp]:
        return [
            item
            for item in self._file.graphic_items
            if isinstance(item, GrTextFp) and item.text == "${REFERENCE}"
        ]


def footprint_pad_numbers(path: Path) -> set[str]:
    """Return the non-empty pad numbers of the ``.kicad_mod`` file at ``path``.

    # Raises
    LegacyFootprintError if the file is in the pre-KiCad-6 format.
    """
    return {pad.number for pad in Footprint.load(path).pads()}


def _default_footprint_effects() -> Effects:
    size = Size(DEFAULT_FOOTPRINT_TEXT_SIZE, DEFAULT_FOOTPRINT_TEXT_SIZE)
    return Effects(font=Font(size=size, thickness=DEFAULT_FOOTPRINT_TEXT_THICKNESS))


def _footprint_text(
    role: TextRole, layer: str, position: Position, effects: Effects | None
) -> FootprintText:
    effects = effects or _default_footprint_effects()
    size = effects.font.size
    return FootprintText(
        role=role,
        layer=layer,
        position=Point(position.x, position.y),
        angle=position.angle or 0.0,
        size=(size.width, size.height),
        thickness=effects.font.thickness,
    )


def _union(boxes: list[Box]) -> Box | None:
    if not boxes:
        return None
    result = boxes[0]
    for box in boxes[1:]:
        result = result.union(box)
    return result


def _point(position: Position) -> Point:
    return Point(position.x, position.y)


def _shape_box(shape: object) -> Box | None:
    """Return the box around ``shape`` including its stroke, or None for an unknown kind."""
    if isinstance(shape, BaseLine | BaseRect):
        points = [_point(shape.start), _point(shape.end)]
    elif isinstance(shape, BaseArc):
        points = [_point(shape.start), _point(shape.mid), _point(shape.end)]
    elif isinstance(shape, BasePoly):
        points = [_point(position) for position in shape.pts]
    elif isinstance(shape, BaseCircle):
        center = _point(shape.center)
        radius = math.dist((center.x, center.y), (shape.end.x, shape.end.y))
        points = [
            Point(center.x - radius, center.y - radius),
            Point(center.x + radius, center.y + radius),
        ]
    else:
        return None
    if not points:
        return None
    stroke = getattr(shape, "stroke", None)
    width = stroke.width if stroke is not None else getattr(shape, "width", 0.0)
    return Box.around(points).inflated((width or 0.0) / 2)


def _pad_box(pad: KicadPad) -> Box:
    """Return the box around the copper of ``pad`` in footprint coordinates."""
    # askiff names KiCad's pad (size X Y) height, width.
    half_x, half_y = pad.shape.size.height / 2, pad.shape.size.width / 2
    local = [
        Point(-half_x, -half_y),
        Point(half_x, -half_y),
        Point(half_x, half_y),
        Point(-half_x, half_y),
    ]
    for primitive in getattr(pad.shape, "primitives", None) or []:
        box = _shape_box(primitive)
        if box is not None:
            local += [Point(box.left, box.top), Point(box.right, box.bottom)]
            local += [Point(box.left, box.bottom), Point(box.right, box.top)]
    angle = math.radians(pad.position.angle or 0.0)
    cos, sin = math.cos(angle), math.sin(angle)
    return Box.around(
        [
            Point(
                pad.position.x + point.x * cos + point.y * sin,
                pad.position.y - point.x * sin + point.y * cos,
            )
            for point in local
        ]
    )


def _marker(item: GrShapeFp) -> Marker | None:
    """Return ``item`` as a triangle or dot marker, or None if it is neither."""
    box = _shape_box(item)
    if box is None:
        return None
    filled = getattr(item, "fill", None) not in (None, FillStylePCBEnum.NONE)
    items = frozenset({str(item.uuid)})
    if isinstance(item, GrPolyFp):
        corners = tuple(dict.fromkeys(Point(point.x, point.y) for point in item.pts))
        if len(corners) != 3 or max(box.width, box.height) > TRIANGLE_MAX_SIDE:
            return None
        return Marker(Pin1Marker.ARROW, box, filled, items, corners)
    if isinstance(item, GrCircleFp):
        radius = math.dist((item.center.x, item.center.y), (item.end.x, item.end.y))
        return Marker(Pin1Marker.DOT, box, filled, items) if radius < DOT_MAX_RADIUS else None
    return None


def _line_triangles(lines: list[GrLineFp]) -> list[Marker]:
    """Return the triangles that three of ``lines`` close, each side at most 1.5 mm."""

    def corner(position: Position) -> tuple[float, float]:
        return (round(position.x, 4), round(position.y, 4))

    short = [
        line
        for line in lines
        if math.dist(corner(line.start), corner(line.end)) <= TRIANGLE_MAX_SIDE
    ]
    at: dict[tuple[float, float], list[GrLineFp]] = {}
    for line in short:
        at.setdefault(corner(line.start), []).append(line)
        at.setdefault(corner(line.end), []).append(line)
    found: dict[frozenset[str], Marker] = {}
    for first in short:
        a, b = corner(first.start), corner(first.end)
        for second in at.get(b, []):
            if second is first:
                continue
            c = corner(second.end) if corner(second.start) == b else corner(second.start)
            for third in at.get(c, []):
                ends = {corner(third.start), corner(third.end)}
                if third is not second and third is not first and ends == {c, a}:
                    items = frozenset(str(line.uuid) for line in (first, second, third))
                    box = Box.around([Point(*a), Point(*b), Point(*c)]).inflated(
                        first.stroke.width / 2 if first.stroke else 0.0
                    )
                    corners = (Point(*a), Point(*b), Point(*c))
                    found[items] = Marker(Pin1Marker.ARROW, box, False, items, corners)
    return list(found.values())


def _rename(symbol: SymbolDefinition, new_name: str) -> None:
    old_name = symbol.lib_id.name
    symbol.lib_id.name = new_name
    symbol.extends = None
    for aspect in symbol.aspects:
        aspect.lib_id.name = new_name + aspect.lib_id.name.removeprefix(old_name)
    for prop in symbol.properties:
        if prop.name == "Value" and prop.value == old_name:
            prop.value = new_name


def _aspects_with_units(symbol: SymbolDefinition) -> Iterator[tuple[int, SymbolAspect]]:
    for aspect in symbol.aspects:
        match = _ASPECT_NAME.match(aspect.lib_id.name)
        yield (int(match["unit"]) if match else 0), aspect


def _aspect(symbol: SymbolDefinition, unit: int) -> SymbolAspect:
    """Return the body-style-1 aspect for ``unit``, creating it when missing."""
    wanted = f"{symbol.lib_id.name}_{unit}_1"
    for aspect in symbol.aspects:
        if aspect.lib_id.name == wanted:
            return aspect
    aspect = SymbolAspect()
    aspect.lib_id.name = wanted
    symbol.aspects.append(aspect)
    symbol.aspects.sort(key=lambda item: item.lib_id.name)
    return aspect


def _text_effects() -> Effects:
    return Effects(font=Font(size=Size(TEXT_SIZE, TEXT_SIZE)))


def _pin_from_kicad(pin: KicadPin, unit: int) -> Pin:
    numbers = pin.number.value
    return Pin(
        number=numbers[0] if numbers else "",
        name=pin.name.value,
        electrical_type=ElectricalType(pin.type.value),
        position=Point(pin.position.x, pin.position.y),
        angle=pin.position.angle or 0,
        length=pin.length,
        hidden=bool(pin.hide),
        unit=unit,
        alternates=tuple(
            Alternate(alternate.name, ElectricalType(alternate.type.value))
            for alternate in pin.alternative_functions
        ),
    )


def _pin_to_kicad(pin: Pin) -> KicadPin:
    font = Font(size=Size(TEXT_SIZE, TEXT_SIZE))
    return KicadPin(
        type=PinType(pin.electrical_type.value),
        shape=PinShape.LINE,
        position=Position(pin.position.x, pin.position.y, pin.angle),
        length=pin.length,
        hide=True if pin.hidden else None,
        name=PinName(value=pin.name, font=font),
        number=PinNumber(value=[pin.number], font=copy.deepcopy(font)),
        alternative_functions=[
            PinAlternative(name=alternate.name, type=PinType(alternate.electrical_type.value))
            for alternate in pin.alternates
        ],
    )
