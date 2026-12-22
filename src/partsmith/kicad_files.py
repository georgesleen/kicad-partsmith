"""Read and write KiCad symbol and footprint files.

This is the only module that imports askiff; the rest of partsmith edits symbols through
it and the value types in ``symbol_model``.
"""

from __future__ import annotations

import copy
import logging
import re
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path

import askiff
from askiff.common import Effects, Font, PinType, Position, Size, Stroke
from askiff.footprint import FootprintFile
from askiff.gritems import (
    FillStyleSymBackground,
    FillStyleSymOutline,
    GrCircleSym,
    GrRectSym,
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

from .symbol_model import Alternate, ElectricalType, Field, Pin, Point, Rectangle

TEXT_SIZE = 1.27
BODY_STROKE_WIDTH = 0.254
_ASKIFF_DIR = askiff.__path__[0]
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
        """Set ``field`` on symbol ``name``, adding it after the last field when new."""
        symbol = self._symbol(name)
        for prop in symbol.properties:
            if prop.name == field.name:
                prop.value = field.value
                prop.hide = True if field.hidden else None
                return
        symbol.properties.append(
            SymProperty(
                name=field.name,
                value=field.value,
                position=Position(0, 0, 0),
                hide=True if field.hidden else None,
                effects=_text_effects(),
                show_name=False,
                do_not_autoplace=False,
            )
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


def footprint_pad_numbers(path: Path) -> set[str]:
    """Return the non-empty pad numbers of the ``.kicad_mod`` file at ``path``.

    # Raises
    LegacyFootprintError if the file is in the pre-KiCad-6 format.
    """
    if path.read_text(encoding="utf-8").lstrip().startswith("(module"):
        raise LegacyFootprintError(
            f"{path} uses the legacy (module ...) format; run: kicad-cli fp upgrade {path.parent}"
        )
    with _capture_askiff_warnings():
        footprint = FootprintFile.from_file(path)
    return {pad.number for pad in footprint.pads if pad.number}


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
