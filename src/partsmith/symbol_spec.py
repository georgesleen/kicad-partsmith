"""Symbol edit specs: a TOML description of a symbol, and the pin edits it implies.

A spec names a target symbol, optionally a template to copy it from, and then fields,
pin edits, a pin layout, and graphics to apply. Pins are referenced by name, or by
number with a ``#`` prefix (``"#59"``).
"""

from __future__ import annotations

import math
import sys
import tomllib
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

from .symbol_model import (
    SIDE_ANGLE,
    Alternate,
    ElectricalType,
    Field,
    Pin,
    Point,
    Rectangle,
    Side,
)

PITCH = 2.54
PIN_LENGTH = 2.54
GAP = ""
_NUMBER_PREFIX = "#"


class Align(StrEnum):
    """Where a side's pins sit along it: from its start (top or left), centered, or at its end."""

    START = "start"
    CENTER = "center"
    END = "end"


_ALIGN_WORDS: dict[str, Align] = {
    "top": Align.START,
    "left": Align.START,
    "center": Align.CENTER,
    "bottom": Align.END,
    "right": Align.END,
}
_VERTICAL_SIDES = (Side.LEFT, Side.RIGHT)


class SpecError(ValueError):
    """A spec that cannot be applied, with the reason."""


@dataclass(frozen=True)
class SymbolReference:
    """A ``LIBRARY:SYMBOL`` reference."""

    library: str
    symbol: str

    @staticmethod
    def parse(text: str) -> SymbolReference:
        """Parse ``LIBRARY:SYMBOL``.

        # Raises
        SpecError if ``text`` is not of that form.
        """
        library, separator, symbol = text.partition(":")
        if not separator or not library or not symbol:
            raise SpecError(f"expected LIBRARY:SYMBOL, got {text!r}")
        return SymbolReference(library, symbol)

    def __str__(self) -> str:
        return f"{self.library}:{self.symbol}"


@dataclass(frozen=True)
class PinRow:
    """One row of a full pin table."""

    number: str
    name: str
    electrical_type: ElectricalType


@dataclass(frozen=True)
class Layout:
    """Pin placement around a rectangular body, in millimetres.

    Each side lists pin references in order: top to bottom for left and right, left to
    right for top and bottom. An empty string leaves a one-pitch gap; a nested list
    stacks pins at one position, with all but the first hidden. ``align`` places a side's
    pins at its start, center (the default), or end.
    """

    width: float
    height: float | None = None
    pitch: float = PITCH
    pin_length: float = PIN_LENGTH
    sides: dict[Side, list[str | list[str]]] = field(default_factory=dict)
    align: dict[Side, Align] = field(default_factory=dict)


@dataclass(frozen=True)
class Circle:
    """A circle to draw, in millimetres."""

    center: Point
    radius: float
    filled: bool = True


@dataclass(frozen=True)
class Text:
    """A text label to draw, centered at ``at``."""

    text: str
    at: Point


@dataclass(frozen=True)
class SymbolSpec:
    """A parsed symbol edit spec."""

    symbol: SymbolReference
    template: SymbolReference | None = None
    fields: tuple[Field, ...] = ()
    pin_table: tuple[PinRow, ...] | None = None
    renames: dict[str, str] = field(default_factory=dict)
    types: dict[str, ElectricalType] = field(default_factory=dict)
    alternates: dict[str, tuple[Alternate, ...]] = field(default_factory=dict)
    layout: Layout | None = None
    circles: tuple[Circle, ...] = ()
    texts: tuple[Text, ...] = ()


def load_spec(path: Path) -> SymbolSpec:
    """Load and parse the spec file at ``path``.

    # Raises
    SpecError on a malformed spec.
    """
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as err:
        raise SpecError(f"{path}: {err}") from err
    try:
        return parse_spec(data)
    except SpecError as err:
        raise SpecError(f"{path}: {err}") from err


def parse_spec(data: dict[str, Any]) -> SymbolSpec:
    """Parse a spec from its TOML table.

    # Raises
    SpecError on a malformed spec.
    """
    unknown = set(data) - {"symbol", "template", "fields", "pins", "layout", "graphics"}
    if unknown:
        raise SpecError(f"unknown spec keys: {', '.join(sorted(unknown))}")
    if "symbol" not in data:
        raise SpecError("spec needs a symbol = 'LIBRARY:SYMBOL' key")
    pins = data.get("pins", {})
    graphics = data.get("graphics", {})
    return SymbolSpec(
        symbol=SymbolReference.parse(data["symbol"]),
        template=SymbolReference.parse(data["template"]) if "template" in data else None,
        fields=tuple(_parse_field(name, value) for name, value in data.get("fields", {}).items()),
        pin_table=_parse_pin_table(pins["table"]) if "table" in pins else None,
        renames=dict(pins.get("rename", {})),
        types={ref: _electrical_type(kind) for ref, kind in pins.get("type", {}).items()},
        alternates={
            ref: tuple(_parse_alternate(item) for item in items)
            for ref, items in pins.get("alternates", {}).items()
        },
        layout=_parse_layout(data["layout"]) if "layout" in data else None,
        circles=tuple(
            Circle(_point(item["center"]), float(item["radius"]), bool(item.get("filled", True)))
            for item in graphics.get("circle", [])
        ),
        texts=tuple(
            Text(str(item["text"]), _point(item["at"])) for item in graphics.get("text", [])
        ),
    )


def edit_pins(pins: list[Pin], spec: SymbolSpec) -> list[Pin]:
    """Apply the spec's pin table, renames, types, and alternates to ``pins``.

    # Raises
    SpecError if a reference matches no pin.
    """
    if spec.pin_table is not None:
        pins = [Pin(row.number, row.name, row.electrical_type) for row in spec.pin_table]
    for ref, name in spec.renames.items():
        pins = _update(pins, ref, name=name)
    for ref, kind in spec.types.items():
        pins = _update(pins, ref, electrical_type=kind)
    for ref, alternates in spec.alternates.items():
        pins = _update(pins, ref, alternates=alternates)
    return pins


def place_pins(pins: list[Pin], layout: Layout) -> tuple[list[Pin], Rectangle]:
    """Place every pin around a body per ``layout`` and return the pins and the body.

    Pin ends land on the ``pitch`` grid. Body edges sit one pin length inside them.

    # Raises
    SpecError if a reference matches no unplaced pin, a pin is left unplaced, or a side's
    pins run past the body.
    """
    _check_on_grid("width", layout.width / 2, layout.pitch)
    vertical = max((len(layout.sides.get(side, [])) for side in _VERTICAL_SIDES), default=0)
    half_height = (
        layout.height / 2
        if layout.height is not None
        else _first_offset(vertical, layout.pitch) + layout.pitch
    )
    _check_on_grid("height", half_height, layout.pitch)
    half_width = layout.width / 2
    remaining = sorted(pins, key=lambda pin: _natural_key(pin.number))
    placed: list[Pin] = []
    for side, entries in layout.sides.items():
        half_extent = half_height if side in _VERTICAL_SIDES else half_width
        start = _start_offset(
            len(entries), layout.align.get(side, Align.CENTER), half_extent, layout.pitch
        )
        reach = half_extent - layout.pitch
        if start > reach + 1e-6 or start - (len(entries) - 1) * layout.pitch < -reach - 1e-6:
            raise SpecError(f"layout {side}: {len(entries)} slots do not fit the body")
        for slot, entry in enumerate(entries):
            offset = start - slot * layout.pitch
            group = [entry] if isinstance(entry, str) else entry
            if group == [GAP]:
                continue
            position = _pin_end(side, offset, half_width, half_height, layout.pin_length)
            for index, ref in enumerate(group):
                pin = _take(remaining, ref, side)
                placed.append(
                    replace(
                        pin,
                        position=position,
                        angle=SIDE_ANGLE[side],
                        length=layout.pin_length,
                        hidden=index > 0,
                    )
                )
    if remaining:
        names = ", ".join(f"{pin.name} (#{pin.number})" for pin in remaining)
        raise SpecError(f"layout leaves pins unplaced: {names}")
    return placed, Rectangle.centered(layout.width, half_height * 2)


def title_positions(
    placed: list[Pin], body: Rectangle, pitch: float = PITCH
) -> tuple[Point, Point]:
    """Return centered Reference and Value positions above the body and any top pins."""
    top = max(body.start.y, body.end.y)
    top += max((pin.length for pin in placed if pin.side is Side.TOP), default=0)
    return Point(0, _mm(top + 2 * pitch)), Point(0, _mm(top + pitch))


def _start_offset(slots: int, align: Align, half_extent: float, pitch: float) -> float:
    """Offset of a side's first slot from the side's center, on the pitch grid."""
    match align:
        case Align.START:
            return half_extent - pitch
        case Align.END:
            return -(half_extent - pitch) + (slots - 1) * pitch
        case Align.CENTER:
            return _first_offset(slots, pitch)


def _first_offset(slots: int, pitch: float) -> float:
    """Offset of the first slot from the side's center, rounded up onto the pitch grid."""
    return math.ceil(round((slots - 1) / 2, 6)) * pitch if slots else 0.0


def _pin_end(
    side: Side, offset: float, half_width: float, half_height: float, length: float
) -> Point:
    along = -offset if side in (Side.TOP, Side.BOTTOM) else offset
    match side:
        case Side.LEFT:
            return Point(_mm(-half_width - length), _mm(along))
        case Side.RIGHT:
            return Point(_mm(half_width + length), _mm(along))
        case Side.TOP:
            return Point(_mm(along), _mm(half_height + length))
        case Side.BOTTOM:
            return Point(_mm(along), _mm(-half_height - length))


def _take(remaining: list[Pin], ref: str, side: Side) -> Pin:
    for index, pin in enumerate(remaining):
        if _matches(pin, ref):
            return remaining.pop(index)
    raise SpecError(f"layout {side}: no unplaced pin matches {ref!r}")


def _update(pins: list[Pin], ref: str, **changes: Any) -> list[Pin]:
    if not any(_matches(pin, ref) for pin in pins):
        raise SpecError(f"no pin matches {ref!r}")
    return [replace(pin, **changes) if _matches(pin, ref) else pin for pin in pins]


def _matches(pin: Pin, ref: str) -> bool:
    if ref.startswith(_NUMBER_PREFIX):
        return pin.number == ref.removeprefix(_NUMBER_PREFIX)
    return pin.name == ref


def _natural_key(number: str) -> tuple[int, str]:
    return (int(number), "") if number.isdigit() else (sys.maxsize, number)


def _check_on_grid(name: str, half: float, pitch: float) -> None:
    if not math.isclose(round(half / pitch) * pitch, half, abs_tol=1e-6):
        raise SpecError(f"layout {name} must be a multiple of {2 * pitch} mm")


def _mm(value: float) -> float:
    return round(value, 4) + 0.0


def _point(value: list[float]) -> Point:
    x, y = value
    return Point(float(x), float(y))


def _electrical_type(text: str) -> ElectricalType:
    try:
        return ElectricalType(text)
    except ValueError as err:
        raise SpecError(f"unknown electrical type {text!r}") from err


def _parse_field(name: str, value: str | dict[str, Any]) -> Field:
    if isinstance(value, str):
        return Field(name, value, hidden=name not in ("Reference", "Value"))
    return Field(name, str(value["value"]), bool(value.get("hidden", True)))


def _parse_alternate(text: str) -> Alternate:
    name, separator, kind = text.rpartition(":")
    if not separator:
        raise SpecError(f"alternate {text!r} must be NAME:type")
    return Alternate(name, _electrical_type(kind))


def _parse_pin_table(rows: list[list[str]]) -> tuple[PinRow, ...]:
    table = []
    for row in rows:
        if len(row) != 3:
            raise SpecError(f"pin table row {row!r} must be [number, name, type]")
        number, name, kind = row
        table.append(PinRow(str(number), name, _electrical_type(kind)))
    numbers = [row.number for row in table]
    duplicates = sorted({number for number in numbers if numbers.count(number) > 1})
    if duplicates:
        raise SpecError(f"pin table repeats numbers: {', '.join(duplicates)}")
    return tuple(table)


def _parse_layout(data: dict[str, Any]) -> Layout:
    if "width" not in data:
        raise SpecError("layout needs a width")
    known = {"width", "height", "pitch", "pin_length", "align", *Side}
    unknown = set(data) - known
    if unknown:
        raise SpecError(f"unknown layout keys: {', '.join(sorted(unknown))}")
    return Layout(
        width=float(data["width"]),
        height=float(data["height"]) if "height" in data else None,
        pitch=float(data.get("pitch", PITCH)),
        pin_length=float(data.get("pin_length", PIN_LENGTH)),
        sides={side: list(data[side]) for side in Side if side in data},
        align={
            Side(side): _parse_align(Side(side), word)
            for side, word in data.get("align", {}).items()
        },
    )


def _parse_align(side: Side, word: str) -> Align:
    allowed = (
        ("top", "center", "bottom") if side in _VERTICAL_SIDES else ("left", "center", "right")
    )
    if word not in allowed:
        raise SpecError(f"layout align {side} must be one of {', '.join(allowed)}, got {word!r}")
    return _ALIGN_WORDS[word]
