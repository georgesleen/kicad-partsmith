"""Create derived passive symbols from LCSC part data."""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from .config import PassiveTypeConfig, get_config
from .errors import ImportErrorWithExitCode
from .footprint_style import fix_footprint_file
from .interaction import prompt_text, prompt_yes_no
from .lcsc_api import LCSCPart, fetch_part
from .libraries import (
    footprint_library_path,
    list_symbol_libraries,
    symbol_library_files,
    symbol_library_path,
)
from .paths import escape_kicad_string
from .selectors import SelectionOption, select_one
from .stock import discover_stock_paths, parse_footprint_reference, require_stock_footprint_dir
from .symbols import (
    SymbolBlock,
    get_first_property_value,
    parse_symbol_properties,
    parse_top_level_symbols,
    rename_symbol,
    render_symbol_library_update,
    set_property_value,
    tag_description_jlcpcb,
    upsert_property,
    validate_symbol_library_text,
)
from .types import LcscId
from .types import lcsc_id as make_lcsc_id

# ---------------------------------------------------------------------------
# Config-based passive type helpers
# ---------------------------------------------------------------------------


def _passive_types() -> dict[str, PassiveTypeConfig]:
    return get_config().passive_types  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Value normalisation
# ---------------------------------------------------------------------------


def normalize_resistance(raw: str) -> str:
    """'5.1kΩ' → '5.1k', '100Ω' → '100R'."""
    value = raw.strip().rstrip("Ω\u2126")  # U+03A9 Ω and U+2126 Ω
    if value and value[-1].isdigit():
        value += "R"
    return value


def normalize_capacitance(raw: str) -> str:
    """'100nF' → '100nF', '10µF' → '10uF'."""
    return raw.strip().replace("µ", "u")


def normalize_value(raw: str, parent_category: str) -> str:
    if parent_category == "Resistors":
        return normalize_resistance(raw)
    if parent_category == "Capacitors":
        return normalize_capacitance(raw)
    return raw.strip()


# ---------------------------------------------------------------------------
# Description builders
# ---------------------------------------------------------------------------


def _strip_tolerance(raw: str) -> str:
    return raw.replace("±", "").strip()


def build_description(part: LCSCPart, value: str) -> str:
    attrs = part.attributes
    if part.parent_category == "Resistors":
        return _build_resistor_description(attrs, value)
    if part.parent_category == "Capacitors":
        return _build_capacitor_description(attrs, value)
    return part.description


def _build_resistor_description(attrs: dict[str, str], value: str) -> str:
    tolerance = _strip_tolerance(attrs.get("Tolerance", ""))
    power = attrs.get("Power") or attrs.get("Power(Watts)") or attrs.get("Power Rating", "")
    voltage = attrs.get("Voltage Rating", "")
    tempco_raw = attrs.get("Temperature Coefficient", "")
    tempco_match = re.search(r"(\d+)\s*ppm", tempco_raw)
    tempco = tempco_match.group(1) if tempco_match else ""

    parts = [f"{value} {tolerance} Resistor".rstrip()]
    if power:
        parts.append(f"{power} Max Power")
    if voltage:
        parts.append(f"{voltage} Max Voltage")
    if tempco:
        parts.append(f"{tempco}ppm")
    return ", ".join(parts)


def _build_capacitor_description(attrs: dict[str, str], value: str) -> str:
    tolerance = _strip_tolerance(attrs.get("Tolerance", ""))
    voltage = attrs.get("Voltage Rating", "")
    dielectric = attrs.get("Temperature Coefficient", "")

    parts = [f"{value} {tolerance} Unpolarized Capacitor".rstrip()]
    if voltage:
        parts.append(f"{voltage} Max Voltage")
    if dielectric:
        parts.append(dielectric)
    return ", ".join(parts)


# ---------------------------------------------------------------------------
# Library / symbol helpers
# ---------------------------------------------------------------------------


def determine_library_name(parent_category: str, package: str) -> str:
    passive_types = _passive_types()
    type_info = passive_types.get(parent_category)
    if not type_info:
        raise ImportErrorWithExitCode(
            f"unsupported passive category: {parent_category}", exit_code=1
        )
    return type_info.library_name_template.format(package=package)


def build_symbol_name(parent_category: str, package: str, value: str) -> str:
    passive_types = _passive_types()
    prefix = passive_types[parent_category].prefix
    return f"{prefix}_{package}_{value}"


def find_base_symbol(library_path: Path) -> SymbolBlock:
    """Return the first non-extended symbol in *library_path*."""
    text = library_path.read_text(encoding="utf-8")
    symbols = parse_top_level_symbols(text)
    for symbol in symbols:
        if "(extends " not in symbol.text:
            return symbol
    raise ImportErrorWithExitCode(f"no base symbol found in {library_path.name}", exit_code=1)


# ---------------------------------------------------------------------------
# New package library
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NewLibrary:
    """A library to create for a package, from the same part type in another package.

    ``stock_footprint`` is the KiCad file to copy into the footprint library, or
    None if the footprint library already has the footprint.
    """

    header: str
    template: SymbolBlock
    template_library: str
    footprint: str
    stock_footprint: Path | None


def _metric_footprint(directory: Path, name_start: str) -> Path | None:
    return next(iter(sorted(directory.glob(f"{name_start}_*Metric.kicad_mod"))), None)


def plan_new_library(parent_category: str, package: str) -> NewLibrary | None:
    """Plan a library for ``package``, or return None if no other package can start it.

    A package can start it if its base symbol uses a footprint named like
    ``R_0402_1005Metric`` from this repo.

    Raises:
        ImportErrorWithExitCode: if neither this repo nor KiCad has a footprint for ``package``.
    """
    prefix = _passive_types()[parent_category].prefix
    library_pattern = re.compile(
        re.escape(determine_library_name(parent_category, "@")).replace("@", r"(\w+)")
    )
    for path in symbol_library_files():
        library_match = library_pattern.fullmatch(path.stem)
        if library_match is None:
            continue
        text = path.read_text(encoding="utf-8")
        symbols = parse_top_level_symbols(text)
        template = next((block for block in symbols if "(extends " not in block.text), None)
        if template is None:
            continue
        properties = parse_symbol_properties(template.text)
        reference = parse_footprint_reference(get_first_property_value(properties, "Footprint"))
        if reference is None:
            continue
        footprint_library, footprint_name = reference
        directory = footprint_library_path(footprint_library)
        name_start = re.escape(f"{prefix}_{library_match.group(1)}")
        if not directory.is_dir() or not re.fullmatch(rf"{name_start}_\d+Metric", footprint_name):
            continue
        stock_footprint = None
        found = _metric_footprint(directory, f"{prefix}_{package}")
        if found is None:
            stock_root = require_stock_footprint_dir(discover_stock_paths())
            stock_footprint = found = next(
                filter(
                    None,
                    (
                        _metric_footprint(library, f"{prefix}_{package}")
                        for library in sorted(stock_root.glob("*.pretty"))
                    ),
                ),
                None,
            )
        if found is None:
            raise ImportErrorWithExitCode(
                f"no {prefix}_{package} footprint in {footprint_library} or in KiCad", exit_code=1
            )
        return NewLibrary(
            header="".join(text.splitlines(keepends=True)[: symbols[0].start]),
            template=template,
            template_library=path.stem,
            footprint=f"{footprint_library}:{found.stem}",
            stock_footprint=stock_footprint,
        )
    return None


def build_first_symbol(new: NewLibrary, name: str, prefix: str, package: str) -> SymbolBlock:
    """Return the template symbol as ``name``, with the footprint of ``package``."""
    text = rename_symbol(new.template.text, new.template.name, name)
    text = set_property_value(text, "Footprint", new.footprint)
    if any(prop.name == "ki_fp_filters" for prop in parse_symbol_properties(text)):
        text = set_property_value(text, "ki_fp_filters", f"{prefix}_{package}_*")
    return SymbolBlock(name=name, start=0, end=0, text=text)


# ---------------------------------------------------------------------------
# Interactive field prompt (show default, let user override)
# ---------------------------------------------------------------------------


def prompt_field(label: str, default: str, *, required: bool = True) -> str:
    """Prompt for a field value, showing the pre-populated default.

    Press Enter to accept the default, or type a new value.
    """
    skip_hint = " (leave blank to skip)" if not required and not default else ""
    suffix = f" [{default}]" if default else ""
    while True:
        response = prompt_text(f"{label}{skip_hint}{suffix}: ").strip()
        if response:
            return response
        if default:
            return default
        if not required:
            return ""
        print(f"{label} is required.")


# ---------------------------------------------------------------------------
# Derived-symbol builder
# ---------------------------------------------------------------------------


def build_derived_symbol_block(
    base_symbol: SymbolBlock,
    new_name: str,
    overrides: dict[str, str],
) -> str:
    """Build a KiCad derived-symbol block that ``extends`` *base_symbol*.

    Property blocks are cloned from the base with values replaced according
    to *overrides*.
    """
    base_properties = parse_symbol_properties(base_symbol.text)
    base_lines = base_symbol.text.splitlines(keepends=True)

    parts: list[str] = []
    parts.append(f'\t(symbol "{escape_kicad_string(new_name)}"\n')
    parts.append(f'\t\t(extends "{escape_kicad_string(base_symbol.name)}")\n')

    for prop in base_properties:
        prop_text = "".join(base_lines[prop.start : prop.end])
        if prop.name in overrides:
            new_value = escape_kicad_string(overrides[prop.name])
            prop_text = re.sub(
                r'(\(property\s+"[^"]*"\s+)"(?:[^"\\]|\\.)*"',
                rf'\1"{new_value}"',
                prop_text,
                count=1,
            )
        parts.append(prop_text)

    parts.append("\t\t(embedded_fonts no)\n")
    parts.append("\t)\n")
    result = "".join(parts)
    existing_names = {prop.name for prop in base_properties}
    for key, val in overrides.items():
        if key not in existing_names:
            result = upsert_property(result, key, val, hidden=True)
    return result


def update_base_symbol_block(
    base_symbol: SymbolBlock,
    overrides: dict[str, str],
) -> str:
    """Update property values of *base_symbol* in place, preserving graphics and pins."""
    base_properties = parse_symbol_properties(base_symbol.text)
    base_lines = base_symbol.text.splitlines(keepends=True)

    out: list[str] = []
    cursor = 0
    for prop in base_properties:
        out.extend(base_lines[cursor : prop.start])
        prop_text = "".join(base_lines[prop.start : prop.end])
        if prop.name in overrides:
            new_value = escape_kicad_string(overrides[prop.name])
            prop_text = re.sub(
                r'(\(property\s+"[^"]*"\s+)"(?:[^"\\]|\\.)*"',
                rf'\1"{new_value}"',
                prop_text,
                count=1,
            )
        out.append(prop_text)
        cursor = prop.end
    out.extend(base_lines[cursor:])
    result = "".join(out)
    existing_names = {prop.name for prop in base_properties}
    for key, val in overrides.items():
        if key not in existing_names:
            result = upsert_property(result, key, val, hidden=True)
    return result


# ---------------------------------------------------------------------------
# Plan dataclass
# ---------------------------------------------------------------------------


@dataclass
class PassivePlan:
    lcsc_id: LcscId
    part: LCSCPart
    value: str
    symbol_name: str
    library_name: str
    library_path: Path
    base_symbol: SymbolBlock
    description: str
    datasheet: str
    manufacturer: str
    mpn: str
    package: str
    spice_warning_override: str
    new_library: NewLibrary | None = None


# ---------------------------------------------------------------------------
# Plan construction
# ---------------------------------------------------------------------------


def build_passive_plan(
    lcsc_id: LcscId,
    interactive: bool,
) -> PassivePlan:
    print(f"Fetching {lcsc_id} from LCSC...")
    part = fetch_part(lcsc_id)

    passive_types = _passive_types()
    if part.parent_category not in passive_types:
        raise ImportErrorWithExitCode(
            f"{lcsc_id} is not a supported passive type (category: {part.parent_category!r})",
            exit_code=1,
        )

    type_info = passive_types[part.parent_category]

    # --- value ---
    raw_value = part.attributes.get(type_info.value_param, "")
    if not raw_value and interactive:
        raw_value = prompt_text("Value not detected. Enter value (e.g. 10k, 100nF): ")
    if not raw_value:
        raise ImportErrorWithExitCode(
            "could not determine component value from LCSC data", exit_code=1
        )
    value = normalize_value(raw_value, part.parent_category)

    # --- library ---
    library_name = determine_library_name(part.parent_category, part.package)
    library_path = symbol_library_path(library_name)

    new_library = (
        None if library_path.exists() else plan_new_library(part.parent_category, part.package)
    )

    if not library_path.exists() and new_library is None and interactive:
        existing = list_symbol_libraries()
        options = [SelectionOption(lib, lib) for lib in existing]
        selected = select_one(
            title=(f"Library {library_name} does not exist — select target library"),
            options=options,
        )
        library_name = selected.value
        library_path = symbol_library_path(library_name)

    if not library_path.exists() and new_library is None:
        raise ImportErrorWithExitCode(
            f"library {library_name} does not exist, and no other package of this part type "
            "can start it; create it with 'partsmith import'",
            exit_code=1,
        )

    base_symbol = new_library.template if new_library else find_base_symbol(library_path)
    symbol_name = build_symbol_name(part.parent_category, part.package, value)
    description = build_description(part, value)
    mpn = part.mpn.replace("/", "_")

    # --- interactive field editing ---
    if interactive:
        print()
        print(f"  Library: {library_name}")
        print(f"  Base:    {base_symbol.name}")
        print()
        value = prompt_field("Value", value)
        # Rebuild symbol name and description if value changed
        symbol_name = build_symbol_name(part.parent_category, part.package, value)
        description = build_description(part, value)
        symbol_name = prompt_field("Symbol name", symbol_name)
        manufacturer = prompt_field("Manufacturer", part.manufacturer)
        mpn = prompt_field("MPN", mpn)
        datasheet = prompt_field("Datasheet", part.datasheet_url, required=False)
        description = prompt_field("Description", description)
        package = prompt_field("Package", part.package)
        spice_warning_override = prompt_field("SPICE Warning Override", "", required=False)
    else:
        manufacturer = part.manufacturer
        datasheet = part.datasheet_url
        package = part.package
        spice_warning_override = ""

    if new_library:
        base_symbol = build_first_symbol(new_library, symbol_name, type_info.prefix, part.package)

    return PassivePlan(
        lcsc_id=lcsc_id,
        part=part,
        value=value,
        symbol_name=symbol_name,
        library_name=library_name,
        library_path=library_path,
        base_symbol=base_symbol,
        description=description,
        datasheet=datasheet,
        manufacturer=manufacturer,
        mpn=mpn,
        package=package,
        spice_warning_override=spice_warning_override,
        new_library=new_library,
    )


# ---------------------------------------------------------------------------
# Apply plan
# ---------------------------------------------------------------------------


def apply_passive_plan(plan: PassivePlan, *, overwrite: bool = False) -> None:
    names = get_config().fields
    jlc_class = plan.part.jlcpcb_part_type
    overrides: dict[str, str] = {
        "Value": plan.value,
        "Datasheet": plan.datasheet or "~",
        "Description": tag_description_jlcpcb(plan.description, jlc_class),
        names.manufacturer: plan.manufacturer,
        names.mpn: plan.mpn,
        names.lcsc_id: plan.lcsc_id,
        names.package: plan.package,
    }
    if jlc_class in {"Basic", "Extended"}:
        overrides[names.jlcpcb_part_class] = jlc_class
    if plan.spice_warning_override:
        overrides[names.spice_warning_override] = plan.spice_warning_override

    if plan.symbol_name == plan.base_symbol.name:
        symbol_block = update_base_symbol_block(
            base_symbol=plan.base_symbol,
            overrides=overrides,
        )
    else:
        symbol_block = build_derived_symbol_block(
            base_symbol=plan.base_symbol,
            new_name=plan.symbol_name,
            overrides=overrides,
        )
    if plan.new_library:
        rendered = f"{plan.new_library.header}{symbol_block.rstrip()}\n)\n"
    else:
        rendered = render_symbol_library_update(
            symbol_library_path=plan.library_path,
            symbol_name=plan.symbol_name,
            symbol_block=symbol_block,
            overwrite=overwrite,
        )
    validate_symbol_library_text(
        symbol_target=plan.library_path,
        content=rendered,
        verbose=False,
    )
    if plan.new_library and plan.new_library.stock_footprint:
        source = plan.new_library.stock_footprint
        library, _ = plan.new_library.footprint.split(":", 1)
        target = footprint_library_path(library) / source.name
        target.write_bytes(source.read_bytes())
        fix_footprint_file(target, get_config().footprint_style)
    plan.library_path.write_text(rendered, encoding="utf-8")


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def parse_passive_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="partsmith passive",
        description="Add a derived passive symbol to a library using LCSC data.",
    )
    parser.add_argument("lcsc_ids", nargs="*", help="LCSC part ID(s), e.g. C25803")
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace an existing symbol with the same name",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Fail instead of prompting for missing values",
    )
    parser.add_argument(
        "--basic-only",
        action="store_true",
        help="Reject parts that are not in-stock JLCPCB Basic parts",
    )
    return parser.parse_args(argv)


def _format_jlcpcb_status(part: LCSCPart) -> str | None:
    parts: list[str] = []
    if part.jlcpcb_part_type is not None:
        if part.jlcpcb_part_type == "Extended":
            parts.append("Extended ($3 feeder fee)")
        else:
            parts.append(part.jlcpcb_part_type)
    if part.stock is not None:
        parts.append(f"{part.stock:,} in stock")
    return ", ".join(parts) if parts else None


def run_passive_creator(argv: list[str] | None = None) -> int:
    args = parse_passive_args(sys.argv[1:] if argv is None else argv)
    interactive = not args.non_interactive and sys.stdin.isatty() and sys.stdout.isatty()

    pending_ids = list(args.lcsc_ids)

    try:
        while True:
            if pending_ids:
                raw_id = pending_ids.pop(0)
            elif interactive:
                raw_id = prompt_text("LCSC ID (or 'q' to quit): ").strip()
                if not raw_id or raw_id.lower() == "q":
                    break
            else:
                break

            try:
                validated_id = make_lcsc_id(raw_id.strip())
            except ValueError as err:
                print(f"Error: {err}", file=sys.stderr)
                if not interactive:
                    return 1
                continue

            try:
                plan = build_passive_plan(validated_id, interactive=interactive)
            except ImportErrorWithExitCode as err:
                print(f"Error: {err}", file=sys.stderr)
                if not interactive:
                    return err.exit_code
                continue

            # --- summary ---
            print()
            print("Import summary:")
            if plan.new_library:
                print(f"  Symbol:       {plan.symbol_name} (first symbol)")
            elif plan.symbol_name == plan.base_symbol.name:
                print(f"  Symbol:       {plan.symbol_name} (updates base symbol)")
            else:
                print(f"  Symbol:       {plan.symbol_name} (extends {plan.base_symbol.name})")
            if plan.new_library:
                print(
                    f"  Library:      {plan.library_name} "
                    f"(new, from {plan.new_library.template_library})"
                )
                print(f"  Footprint:    {plan.new_library.footprint}")
            else:
                print(f"  Library:      {plan.library_name}")
            print(f"  Value:        {plan.value}")
            print(f"  Manufacturer: {plan.manufacturer}")
            print(f"  MPN:          {plan.mpn}")
            print(f"  LCSC ID:      {plan.lcsc_id}")
            jlc_status = _format_jlcpcb_status(plan.part)
            if jlc_status:
                print(f"  JLCPCB:       {jlc_status}")
            print(f"  Datasheet:    {plan.datasheet or '~'}")
            print(f"  Description:  {plan.description}")
            print(f"  Package:      {plan.package}")
            if plan.spice_warning_override:
                print(f"  SPICE Override: {plan.spice_warning_override}")

            is_extended = plan.part.jlcpcb_part_type == "Extended"
            is_oos = plan.part.stock == 0
            if is_extended:
                print(
                    f"  Warning:      {plan.lcsc_id} is a JLCPCB Extended part "
                    "($3 feeder fee); prefer a Basic part if available."
                )
            if is_oos:
                print(f"  Warning:      {plan.lcsc_id} is currently OUT OF STOCK.")
            print()

            if args.basic_only and (plan.part.jlcpcb_part_type != "Basic" or is_oos):
                print(
                    f"Error: {plan.lcsc_id} rejected by --basic-only "
                    f"(status: {jlc_status or 'unknown'})",
                    file=sys.stderr,
                )
                if not interactive:
                    return 1
                continue

            proceed_default = not (is_extended or is_oos)
            if interactive and not prompt_yes_no("Proceed?", default=proceed_default):
                continue

            try:
                apply_passive_plan(plan, overwrite=args.overwrite)
                print(f"Added {plan.symbol_name} to {plan.library_name}.")
                if plan.new_library:
                    print("Run 'partsmith setup' to register the new library in KiCad.")
            except ImportErrorWithExitCode as err:
                print(f"Error: {err}", file=sys.stderr)
                if not interactive:
                    return err.exit_code
                continue

            if not interactive and not pending_ids:
                break

            print()
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 1

    return 0
