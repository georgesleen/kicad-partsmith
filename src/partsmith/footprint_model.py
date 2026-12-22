"""Value types for the footprint content that partsmith checks and edits."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from .symbol_model import Point


@dataclass(frozen=True)
class Box:
    """An axis-aligned rectangle in footprint coordinates, in millimetres."""

    left: float
    top: float
    right: float
    bottom: float

    @staticmethod
    def around(points: list[Point]) -> Box:
        """Return the smallest box that holds ``points``; ``points`` is not empty."""
        xs = [point.x for point in points]
        ys = [point.y for point in points]
        return Box(min(xs), min(ys), max(xs), max(ys))

    @property
    def center(self) -> Point:
        """The center of the box."""
        return Point((self.left + self.right) / 2, (self.top + self.bottom) / 2)

    @property
    def width(self) -> float:
        """The extent along x."""
        return self.right - self.left

    @property
    def height(self) -> float:
        """The extent along y."""
        return self.bottom - self.top

    def inflated(self, margin: float) -> Box:
        """Return the box grown by ``margin`` on every side."""
        return Box(self.left - margin, self.top - margin, self.right + margin, self.bottom + margin)

    def union(self, other: Box) -> Box:
        """Return the smallest box that holds both boxes."""
        return Box(
            min(self.left, other.left),
            min(self.top, other.top),
            max(self.right, other.right),
            max(self.bottom, other.bottom),
        )

    def overlaps(self, other: Box) -> bool:
        """Return whether the two boxes share area; touching edges do not count."""
        return (
            self.left < other.right
            and other.left < self.right
            and self.top < other.bottom
            and other.top < self.bottom
        )

    def distance_to(self, point: Point) -> float:
        """Return the distance from ``point`` to the box, 0 inside it."""
        dx = max(self.left - point.x, 0.0, point.x - self.right)
        dy = max(self.top - point.y, 0.0, point.y - self.bottom)
        return float((dx * dx + dy * dy) ** 0.5)


@dataclass(frozen=True)
class Pad:
    """A copper pad: its number and the box around its copper."""

    number: str
    box: Box


class TextRole(StrEnum):
    """The footprint texts that the style rules size."""

    REFERENCE = "Reference"
    VALUE = "Value"
    FAB_REFERENCE = "${REFERENCE}"


@dataclass(frozen=True)
class FootprintText:
    """A Reference, Value, or fabrication ``${REFERENCE}`` text.

    ``size`` and ``thickness`` are in millimetres; ``angle`` is in degrees.
    """

    role: TextRole
    layer: str
    position: Point
    angle: float
    size: tuple[float, float]
    thickness: float | None


class Pin1Marker(StrEnum):
    """The silkscreen mark that shows pin 1."""

    ARROW = "arrow"
    DOT = "dot"


@dataclass(frozen=True)
class Marker:
    """A possible pin-1 marker on the front silkscreen.

    ``corners`` holds a triangle's corners and is empty for a dot. ``items`` holds the
    UUIDs of the drawing items that form the marker.
    """

    kind: Pin1Marker
    box: Box
    filled: bool
    items: frozenset[str]
    corners: tuple[Point, ...] = ()
