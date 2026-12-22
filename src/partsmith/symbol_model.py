"""Plain value types for symbol editing, independent of any KiCad file library."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from enum import StrEnum


class ElectricalType(StrEnum):
    """A KiCad pin electrical type."""

    PASSIVE = "passive"
    POWER_IN = "power_in"
    POWER_OUT = "power_out"
    INPUT = "input"
    OUTPUT = "output"
    BIDIRECTIONAL = "bidirectional"
    OPEN_COLLECTOR = "open_collector"
    OPEN_EMITTER = "open_emitter"
    FREE = "free"
    UNSPECIFIED = "unspecified"
    NO_CONNECT = "no_connect"
    TRI_STATE = "tri_state"


class Side(StrEnum):
    """The body edge a pin attaches to."""

    LEFT = "left"
    RIGHT = "right"
    TOP = "top"
    BOTTOM = "bottom"


SIDE_ANGLE: dict[Side, float] = {Side.LEFT: 0, Side.RIGHT: 180, Side.TOP: 270, Side.BOTTOM: 90}
"""Pin angle in degrees for each side; KiCad points the angle from the pin end to the body."""


@dataclass(frozen=True)
class Point:
    """A position in symbol coordinates, in millimetres with Y up."""

    x: float
    y: float


@dataclass(frozen=True)
class Alternate:
    """An alternate pin function."""

    name: str
    electrical_type: ElectricalType


@dataclass(frozen=True)
class Pin:
    """A symbol pin.

    ``position`` is the connection end, ``angle`` is in degrees, ``length`` is in millimetres.
    """

    number: str
    name: str
    electrical_type: ElectricalType
    position: Point = Point(0, 0)
    angle: float = 0
    length: float = 2.54
    hidden: bool = False
    unit: int = 1
    alternates: tuple[Alternate, ...] = field(default=())

    @property
    def side(self) -> Side:
        """The body edge this pin attaches to, from its angle."""
        return {0: Side.LEFT, 180: Side.RIGHT, 270: Side.TOP, 90: Side.BOTTOM}[
            round(self.angle) % 360
        ]


@dataclass(frozen=True)
class Rectangle:
    """An axis-aligned rectangle from two opposite corners, in millimetres."""

    start: Point
    end: Point

    @staticmethod
    def centered(width: float, height: float) -> Rectangle:
        """Return a rectangle of ``width`` by ``height`` centered on the origin."""
        return Rectangle(Point(-width / 2, height / 2), Point(width / 2, -height / 2))


@dataclass(frozen=True)
class Field:
    """A symbol property such as Value, Footprint, or LCSC ID."""

    name: str
    value: str
    hidden: bool = True


def natural_number_key(number: str) -> tuple[int, str]:
    """Return a sort key that orders numeric pin or pad numbers first, by value."""
    return (int(number), "") if number.isdigit() else (sys.maxsize, number)
