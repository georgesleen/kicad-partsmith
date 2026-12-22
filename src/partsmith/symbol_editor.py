"""``partsmith sym``: build symbols from specs, then show, check, and render them."""

from __future__ import annotations

import argparse
import math
import shutil
import sys
import tempfile
from collections import Counter
from pathlib import Path

from .kicad_cli import resave_symbol_library
from .kicad_files import LegacyFootprintError, SymbolLibrary, footprint_pad_numbers
from .libraries import footprint_library_path, symbol_library_path
from .preview import render_symbol_png
from .stock import discover_stock_paths
from .symbol_model import Pin, Rectangle
from .symbol_spec import (
    PITCH,
    SpecError,
    SymbolReference,
    SymbolSpec,
    edit_pins,
    load_spec,
    place_pins,
    title_positions,
)

FOOTPRINT_FIELD = "Footprint"


def apply_spec(spec: SymbolSpec, replace_existing: bool) -> SymbolLibrary:
    """Build or edit the spec's symbol in its library, save it, and return the library.

    # Raises
    SpecError if the spec cannot be applied.
    """
    library = SymbolLibrary.load(_require(symbol_library_path(spec.symbol.library)))
    name = spec.symbol.symbol
    exists = name in library.names()
    if spec.template is not None:
        if exists and not replace_existing:
            raise SpecError(f"{spec.symbol} exists; pass --replace to rebuild it from the template")
        if exists:
            library.remove_symbol(name)
        source = SymbolLibrary.load(resolve_symbol_library(spec.template.library))
        library.copy_symbol(source, spec.template.symbol, name)
    elif not exists:
        raise SpecError(f"{spec.symbol} does not exist and the spec names no template")

    for field in spec.fields:
        library.set_field(name, field)
    pins = edit_pins(library.pins(name), spec)
    if spec.layout is not None:
        pins, body = place_pins(pins, spec.layout)
        library.set_body(name, body)
        reference_at, value_at = title_positions(pins, body, spec.layout.pitch)
        library.move_field(name, "Reference", reference_at)
        library.move_field(name, "Value", value_at)
    library.replace_pins(name, pins)
    for circle in spec.circles:
        library.add_circle(name, circle.center, circle.radius, circle.filled)
    for text in spec.texts:
        library.add_text(name, text.text, text.at)
    library.save()
    return library


def resolve_symbol_library(library: str) -> Path:
    """Return the path of symbol library ``library``, in the repo or else in KiCad's stock set.

    # Raises
    SpecError if neither has it.
    """
    local = symbol_library_path(library)
    if local.is_file():
        return local
    stock_dir = discover_stock_paths().symbol_dir
    if stock_dir is not None and (stock_dir / f"{library}.kicad_sym").is_file():
        return stock_dir / f"{library}.kicad_sym"
    raise SpecError(f"no symbol library {library!r} in the repo or the KiCad stock libraries")


def resolve_footprint(reference: str) -> Path:
    """Return the ``.kicad_mod`` path for a ``LIBRARY:FOOTPRINT`` field value.

    # Raises
    SpecError if the footprint cannot be found.
    """
    parsed = SymbolReference.parse(reference)
    candidates = [footprint_library_path(parsed.library)]
    stock_dir = discover_stock_paths().footprint_dir
    if stock_dir is not None:
        candidates.append(stock_dir / f"{parsed.library}.pretty")
    for directory in candidates:
        path = directory / f"{parsed.symbol}.kicad_mod"
        if path.is_file():
            return path
    raise SpecError(f"footprint {reference!r} not found in the repo or the KiCad stock libraries")


def pin_pad_problems(pins: list[Pin], pads: set[str]) -> list[str]:
    """Return mismatches between symbol pin numbers and footprint pad numbers."""
    numbers = {pin.number for pin in pins}
    problems = [f"pin {number} has no pad" for number in sorted(numbers - pads)]
    problems += [f"pad {number} has no pin" for number in sorted(pads - numbers)]
    return problems


def geometry_problems(pins: list[Pin], body: Rectangle | None) -> list[str]:
    """Return pins off the pitch grid, overlapping visible pins, and an off-center body."""
    problems = [
        f"pin {pin.number} ({pin.name}) end ({pin.position.x}, {pin.position.y}) is off the "
        f"{PITCH} mm grid"
        for pin in pins
        if not (_on_grid(pin.position.x) and _on_grid(pin.position.y))
    ]
    stacked = Counter((pin.unit, pin.position) for pin in pins if not pin.hidden)
    problems += [
        f"visible pins overlap at ({position.x}, {position.y})"
        for (_, position), count in stacked.items()
        if count > 1
    ]
    if body is not None:
        center_x = (body.start.x + body.end.x) / 2
        center_y = (body.start.y + body.end.y) / 2
        if not (
            math.isclose(center_x, 0, abs_tol=1e-6) and math.isclose(center_y, 0, abs_tol=1e-6)
        ):
            problems.append(f"body is centered at ({center_x}, {center_y}), not the origin")
    return problems


def check_symbol(library: SymbolLibrary, name: str) -> list[str]:
    """Return every pin, pad, and geometry problem of symbol ``name``."""
    pins = library.pins(name)
    problems = geometry_problems(pins, library.body(name))
    footprint = {field.name: field.value for field in library.fields(name)}.get(FOOTPRINT_FIELD)
    if not footprint:
        return [*problems, "symbol has no Footprint"]
    try:
        pads = footprint_pad_numbers(resolve_footprint(footprint))
    except (SpecError, LegacyFootprintError) as err:
        return [*problems, str(err)]
    return problems + pin_pad_problems(pins, pads)


def describe_symbol(library: SymbolLibrary, name: str) -> str:
    """Return a readable listing of the fields and pins of symbol ``name``."""
    lines = [f"{name} ({library.path.name})", "", "fields:"]
    for field in library.fields(name):
        lines.append(f"  {field.name} = {field.value!r}{'' if field.hidden else '  (shown)'}")
    lines += ["", "pins:"]
    for pin in sorted(
        library.pins(name), key=lambda pin: (pin.side, -pin.position.y, pin.position.x)
    ):
        flags = " hidden" if pin.hidden else ""
        alternates = f"  +{len(pin.alternates)} alternates" if pin.alternates else ""
        lines.append(
            f"  {pin.number:>4} {pin.name:<16} {pin.electrical_type:<14} {pin.side:<6} "
            f"({pin.position.x}, {pin.position.y}){flags}{alternates}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """Run ``partsmith sym`` and return its exit code."""
    parser = argparse.ArgumentParser(
        prog="partsmith sym",
        description="Build symbols from specs, then show, check, or render them.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    apply_parser = commands.add_parser("apply", help="build or edit a symbol from a TOML spec")
    apply_parser.add_argument("spec", type=Path)
    apply_parser.add_argument(
        "--replace", action="store_true", help="rebuild an existing symbol from its template"
    )
    for command, summary in (
        ("show", "list a symbol's fields and pins"),
        ("check", "check pins against the footprint and the grid"),
    ):
        commands.add_parser(command, help=summary).add_argument("symbol", help="LIBRARY:SYMBOL")
    render_parser = commands.add_parser("render", help="render a symbol to PNG")
    render_parser.add_argument("symbol", help="LIBRARY:SYMBOL")
    render_parser.add_argument("-o", "--output", type=Path, required=True)
    args = parser.parse_args(argv)

    try:
        if args.command == "apply":
            spec = load_spec(args.spec)
            library = apply_spec(spec, args.replace)
            resave_symbol_library(library.path)
            _warn(library)
            print(f"wrote {spec.symbol} to {library.path}")
            problems = check_symbol(library, spec.symbol.symbol)
            return _report(problems)
        reference = SymbolReference.parse(args.symbol)
        library = SymbolLibrary.load(resolve_symbol_library(reference.library))
        _warn(library)
        if args.command == "show":
            print(describe_symbol(library, reference.symbol))
            return 0
        if args.command == "check":
            return _report(check_symbol(library, reference.symbol))
        return _render(library, reference.symbol, args.output)
    except (SpecError, KeyError) as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1


def _render(library: SymbolLibrary, name: str, output: Path) -> int:
    with tempfile.TemporaryDirectory() as scratch:
        png = render_symbol_png(library.path, name, Path(scratch))
        if png is None:
            print(f"Error: kicad-cli could not render {name}", file=sys.stderr)
            return 1
        shutil.copy(png, output)
    print(f"rendered {name} to {output}")
    return 0


def _warn(library: SymbolLibrary) -> None:
    for warning in library.warnings:
        print(f"warning: {library.path.name}: not modelled by askiff: {warning}", file=sys.stderr)


def _report(problems: list[str]) -> int:
    for problem in problems:
        print(f"  problem: {problem}")
    print("check passed" if not problems else f"{len(problems)} problem(s)")
    return 0 if not problems else 1


def _require(path: Path) -> Path:
    if not path.is_file():
        raise SpecError(f"no symbol library at {path}")
    return path


def _on_grid(value: float) -> bool:
    return math.isclose(round(value / PITCH) * PITCH, value, abs_tol=1e-6)
