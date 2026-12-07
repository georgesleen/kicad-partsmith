from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast, get_args

from .categories import library_for_categories, load_category_libraries, record_category_library
from .config import get_config
from .converter import Converter, resolve_converter_command, run_converter
from .errors import BackNavigation, ImportErrorWithExitCode
from .families import suggest_for_part
from .footprints import (
    copy_file,
    ensure_writable_path,
    parse_footprint_name,
    rewrite_model_paths,
    write_footprint,
)
from .interaction import Prompter, TerminalPrompter
from .kicad_setup import KICAD_VERSION, default_config_dir, register_libraries
from .lcsc_api import LCSCPart, fetch_part
from .libraries import (
    create_footprint_library,
    create_symbol_library,
    find_symbols_by_lcsc_id,
    footprint_library_path,
    list_footprint_libraries,
    list_library_footprints,
    list_library_symbols,
    list_symbol_libraries,
    normalize_library_name,
    symbol_library_files,
    symbol_library_path,
)
from .paths import (
    MODEL_EXTENSIONS,
    display_path,
    model_reference_path,
    models_dir_state_value,
    slugify,
)
from .preview import (
    footprint_preview_lines,
    render_footprint_png,
    render_symbol_png,
    symbol_preview_lines,
)
from .review import FileChange, ImportRecord, record_file, record_symbol, review_import
from .selectors import SelectionOption, options_from_values
from .state import get_state_str, load_state, save_state
from .stock import (
    StockPaths,
    discover_stock_paths,
    extract_stock_symbol,
    extract_symbol_from_file,
    list_stock_footprint_libraries,
    list_stock_footprints,
    list_stock_symbol_libraries,
    list_stock_symbols,
    parse_footprint_reference,
    resolve_stock_footprint_models,
    stock_footprint_path,
)
from .symbols import (
    PropertyBlock,
    SymbolBlock,
    extract_single_symbol,
    get_first_property_value,
    parse_symbol_properties,
    prepare_symbol_block,
    property_value_or_blank,
    rename_symbol,
    render_symbol_library_update,
    sanitize_symbol_name,
    validate_symbol_library_text,
)
from .types import ConverterCommand, LcscId
from .types import lcsc_id as parse_lcsc_id

SymbolMode = Literal["generated", "existing", "stock", "none"]
FootprintMode = Literal["generated", "existing", "stock", "none"]


@dataclass
class SymbolSourceChoice:
    """Symbol source for an import."""

    mode: SymbolMode
    existing_library: str | None = None
    existing_symbol: str | None = None
    stock_library: str | None = None
    stock_symbol: str | None = None


@dataclass
class FootprintLinkChoice:
    """Footprint source for an import and the symbol's link to it."""

    mode: FootprintMode
    existing_library: str | None = None
    existing_footprint: str | None = None
    stock_library: str | None = None
    stock_footprint: str | None = None

    def reference(self, generated_library: str | None, generated_footprint: str | None) -> str:
        # Repo-specific mapping stays here. The converter only stages a generated
        # footprint; linking to an existing repo footprint or copying a KiCad stock
        # footprint is handled entirely by the wrapper after staging.
        if self.mode in {"generated", "stock"}:
            if not generated_library or not generated_footprint:
                label = "generated" if self.mode == "generated" else "stock"
                raise ImportErrorWithExitCode(
                    f"{label} footprint link requested without an imported footprint",
                    exit_code=1,
                )
            return f"{generated_library}:{generated_footprint}"
        if self.mode == "existing":
            if not self.existing_library or not self.existing_footprint:
                raise ImportErrorWithExitCode(
                    "existing footprint link requested without a selected footprint",
                    exit_code=1,
                )
            return f"{self.existing_library}:{self.existing_footprint}"
        return ""


@dataclass
class ImportPlan:
    lcsc_id: LcscId
    converter_command: ConverterCommand | None
    stage_name: str
    part: LCSCPart | None
    import_symbol: bool
    import_3d: bool
    symbol_library: str | None
    footprint_library: str | None
    models_dir: Path | None
    footprint_link: FootprintLinkChoice
    symbol_name: str
    reference: str
    value: str
    manufacturer: str
    mpn: str
    datasheet: str
    description: str
    package: str
    field_validation_override: str
    spice_warning_override: str
    overwrite_symbol: bool
    overwrite_footprint: bool
    overwrite_models: bool
    verbose: bool
    symbol_source: SymbolSourceChoice | None = None
    stock_paths: StockPaths | None = None

    @property
    def effective_symbol_mode(self) -> SymbolMode:
        """Resolved symbol mode, falling back to ``import_symbol`` when unset."""
        if self.symbol_source is not None:
            return self.symbol_source.mode
        return "generated" if self.import_symbol else "none"

    @property
    def import_footprint(self) -> bool:
        """Whether the plan writes a footprint into a repo library (EasyEDA or KiCad stock)."""
        return self.footprint_link.mode in {"generated", "stock"}

    @property
    def needs_converter(self) -> bool:
        """Whether the plan requires running easyeda2kicad."""
        return self.effective_symbol_mode == "generated" or self.footprint_link.mode == "generated"


@dataclass
class StagedArtifacts:
    stage_dir: Path
    output_base: Path
    symbol_block: SymbolBlock | None
    staged_symbol_path: Path | None
    staged_properties: list[PropertyBlock]
    staged_footprint_path: Path | None
    staged_footprint_name: str | None
    staged_model_paths: list[Path]
    converter_result: subprocess.CompletedProcess[str] | None


def run_import(args: argparse.Namespace) -> None:
    state = load_state()
    terminal = not args.non_interactive and sys.stdin.isatty() and sys.stdout.isatty()
    ui: Prompter | None = TerminalPrompter() if terminal else None

    plan = build_initial_plan(args=args, state=state, ui=ui)
    artifacts = stage_converter_output(plan)
    plan = enrich_plan_with_metadata(
        plan=plan,
        args=args,
        artifacts=artifacts,
        ui=ui,
    )
    validate_plan(plan=plan, artifacts=artifacts)

    summary = render_summary(plan=plan, artifacts=artifacts)
    if ui is not None:
        print(summary)
        if not ui.yes_no("Proceed with this import?", default=True):
            raise ImportErrorWithExitCode("import cancelled", exit_code=1)

    record = apply_import_plan(plan=plan, artifacts=artifacts, ui=ui)
    if ui is not None and not args.no_review:
        if not review_import(record, review_dir=artifacts.stage_dir / "review", ui=ui):
            raise ImportErrorWithExitCode("import reverted", exit_code=1)
    save_state(build_next_state(plan=plan))
    remember_category_library(plan)
    if ui is not None:
        print("Import completed.")
    else:
        print(summary)


def remember_category_library(plan: ImportPlan) -> None:
    """Save the plan's symbol library for its LCSC category if the table has no entry."""
    if plan.part is None or not plan.symbol_library:
        return
    path = get_config().category_file_path
    if record_category_library(path, plan.part.category, plan.symbol_library):
        print(f"Saved {plan.symbol_library} as the library for {plan.part.category!r}.")


def lookup_part(lcsc_id: LcscId) -> LCSCPart | None:
    """Fetch LCSC metadata for a part, or print a warning and return None on failure."""
    try:
        return fetch_part(lcsc_id)
    except ImportErrorWithExitCode as err:
        print(f"Warning: {err}")
        return None


def build_initial_plan(
    args: argparse.Namespace,
    state: dict[str, object],
    ui: Prompter | None,
    lookup: Callable[[LcscId], LCSCPart | None] = lookup_part,
    stock_paths: StockPaths | None = None,
) -> ImportPlan:
    lcsc_id = normalize_lcsc_id(
        resolve_text_value(
            args.lcsc_id,
            prompt="LCSC ID",
            ui=ui,
            allow_blank=False,
        )
    )
    part = None
    if ui is not None:
        part = lookup(lcsc_id)
        if part is not None:
            print(describe_part(part))
        confirm_not_duplicate(lcsc_id, ui)
    category_library = (
        library_for_categories(
            load_category_libraries(get_config().category_file_path),
            [part.category, part.parent_category],
        )
        if part is not None
        else None
    )

    resolved_stock_paths: StockPaths | None = stock_paths

    def get_stock_paths() -> StockPaths:
        nonlocal resolved_stock_paths
        if resolved_stock_paths is None:
            resolved_stock_paths = discover_stock_paths()
        return resolved_stock_paths

    symbol_source = resolve_symbol_source_choice(
        args=args,
        state=state,
        ui=ui,
        category_library=category_library,
        get_stock_paths=get_stock_paths,
    )
    import_symbol = symbol_source.mode != "none"
    symbol_library = (
        resolve_library_choice(
            provided=args.symbol_lib,
            prompt_title="Select symbol library",
            existing=list_symbol_libraries(),
            default=(
                symbol_source.existing_library
                or category_library
                or get_state_str(state, "last_symbol_lib")
            ),
            ui=ui,
            create_label="Create new symbol library...",
            preview=list_library_symbols,
        )
        if import_symbol
        else None
    )

    stock_symbol_footprint_hint: tuple[str, str] | None = None
    if symbol_source.mode == "stock" and symbol_source.stock_library and symbol_source.stock_symbol:
        stock_block = extract_stock_symbol(
            symbol_source.stock_library, symbol_source.stock_symbol, get_stock_paths()
        )
        stock_fp_ref = get_first_property_value(
            parse_symbol_properties(stock_block.text), "Footprint"
        )
        stock_symbol_footprint_hint = parse_footprint_reference(stock_fp_ref)

    footprint_link = resolve_footprint_link_choice(
        args=args,
        state=state,
        ui=ui,
        import_symbol=import_symbol,
        symbol_library=symbol_library,
        get_stock_paths=get_stock_paths,
        stock_footprint_hint=stock_symbol_footprint_hint,
    )
    import_footprint = footprint_link.mode in {"generated", "stock"}
    if not import_symbol and not import_footprint:
        raise ImportErrorWithExitCode(
            "nothing to import: enable a symbol or a footprint to copy/import",
            exit_code=1,
        )

    needs_converter = symbol_source.mode == "generated" or footprint_link.mode == "generated"
    converter_command = (
        resolve_converter_command(args.converter_command) if needs_converter else None
    )

    footprint_prompt_title = (
        "Select footprint library for the copied KiCad footprint"
        if footprint_link.mode == "stock"
        else "Select footprint library for the EasyEDA footprint"
    )
    footprint_library = (
        resolve_library_choice(
            provided=args.footprint_lib,
            prompt_title=footprint_prompt_title,
            existing=list_footprint_libraries(),
            default=first_existing(
                [symbol_library, get_state_str(state, "last_footprint_lib")],
                list_footprint_libraries(),
            ),
            ui=ui,
            create_label="Create new footprint library...",
            preview=list_library_footprints,
        )
        if import_footprint
        else None
    )
    model_prompt = (
        "Copy KiCad stock 3D models into repo"
        if footprint_link.mode == "stock"
        else "Import 3D models"
    )
    import_3d = import_footprint and resolve_import_flag(
        explicit=False if args.no_3d else None,
        ui=ui,
        prompt=model_prompt,
        default=True,
    )
    models_dir = (
        resolve_models_dir(
            provided=args.models_dir,
            default=get_state_str(state, "last_models_dir")
            or display_path(get_config().model_path),
            ui=ui,
        )
        if import_3d
        else None
    )

    return ImportPlan(
        lcsc_id=lcsc_id,
        converter_command=converter_command,
        stage_name=args.name or slugify(lcsc_id),
        part=part,
        import_symbol=import_symbol,
        import_3d=import_3d,
        symbol_library=symbol_library,
        footprint_library=footprint_library,
        models_dir=models_dir,
        footprint_link=footprint_link,
        symbol_name="",
        reference="",
        value="",
        manufacturer="",
        mpn="",
        datasheet="",
        description="",
        package="",
        field_validation_override="",
        spice_warning_override="",
        overwrite_symbol=args.overwrite_symbol,
        overwrite_footprint=args.overwrite_footprint,
        overwrite_models=args.overwrite_models,
        verbose=args.verbose,
        symbol_source=symbol_source,
        stock_paths=resolved_stock_paths,
    )


def describe_part(part: LCSCPart) -> str:
    """Return a short multi-line summary of an LCSC part."""
    category = " > ".join(name for name in (part.parent_category, part.category) if name)
    lines = [f"{part.lcsc_id}: {part.manufacturer} {part.mpn}".rstrip()]
    if part.description:
        lines.append(f"  {part.description}")
    if category:
        lines.append(f"  {category}" + (f", package {part.package}" if part.package else ""))
    return "\n".join(lines)


def confirm_not_duplicate(lcsc_id: LcscId, ui: Prompter) -> None:
    """Ask before importing an LCSC ID that a repo symbol already carries."""
    matches = find_symbols_by_lcsc_id(lcsc_id, symbol_library_files())
    if not matches:
        return
    print(f"{lcsc_id} is already in the repo: " + ", ".join(matches))
    if not ui.yes_no("Import it again?", default=False):
        raise ImportErrorWithExitCode("import cancelled", exit_code=1)


def stage_converter_output(plan: ImportPlan, convert: Converter = run_converter) -> StagedArtifacts:
    stage_dir = get_config().tmp_path / plan.stage_name
    output_base = stage_dir / "generated"
    reset_stage_dir(stage_dir)

    converter_result: subprocess.CompletedProcess[str] | None = None
    symbol_block: SymbolBlock | None = None
    staged_symbol_path: Path | None = None
    staged_properties: list[PropertyBlock] = []
    staged_footprint_path: Path | None = None
    staged_footprint_name: str | None = None
    staged_model_paths: list[Path] = []

    if plan.needs_converter:
        if plan.converter_command is None:
            raise ImportErrorWithExitCode("converter command is missing", exit_code=1)
        converter_result = convert(
            converter_command=plan.converter_command,
            lcsc_id=plan.lcsc_id,
            output_base=output_base,
            verbose=plan.verbose,
        )

        easyeda_symbol_path = output_base.with_suffix(".kicad_sym")
        easyeda_footprint_dir = output_base.with_suffix(".pretty")
        easyeda_model_dir = output_base.with_suffix(".3dshapes")

        if not easyeda_symbol_path.is_file():
            raise ImportErrorWithExitCode(
                f"converter did not produce {easyeda_symbol_path}", exit_code=3
            )
        if not easyeda_footprint_dir.is_dir():
            raise ImportErrorWithExitCode(
                f"converter did not produce {easyeda_footprint_dir}", exit_code=3
            )

        if plan.effective_symbol_mode == "generated":
            staged_symbol_path = easyeda_symbol_path
            symbol_block = extract_single_symbol(easyeda_symbol_path)
            staged_properties = parse_symbol_properties(symbol_block.text)

        footprint_files = sorted(easyeda_footprint_dir.glob("*.kicad_mod"))
        if len(footprint_files) != 1:
            raise ImportErrorWithExitCode(
                f"expected exactly one staged footprint, found {len(footprint_files)}",
                exit_code=3,
            )
        if plan.footprint_link.mode == "generated":
            staged_footprint_path = footprint_files[0]
            staged_footprint_name = parse_footprint_name(staged_footprint_path)
            staged_model_paths = (
                sorted(
                    path
                    for path in easyeda_model_dir.iterdir()
                    if path.is_file() and path.suffix.lower() in MODEL_EXTENSIONS
                )
                if easyeda_model_dir.is_dir()
                else []
            )

    stock_paths = plan.stock_paths
    if plan.effective_symbol_mode == "existing":
        if (
            plan.symbol_source is None
            or not plan.symbol_source.existing_library
            or not plan.symbol_source.existing_symbol
        ):
            raise ImportErrorWithExitCode(
                "existing repo symbol copy requires library and symbol name",
                exit_code=1,
            )
        symbol_block = extract_symbol_from_file(
            symbol_library_path(plan.symbol_source.existing_library),
            plan.symbol_source.existing_symbol,
            label="existing",
        )
        staged_properties = parse_symbol_properties(symbol_block.text)

    if plan.effective_symbol_mode == "stock":
        if (
            plan.symbol_source is None
            or not plan.symbol_source.stock_library
            or not plan.symbol_source.stock_symbol
        ):
            raise ImportErrorWithExitCode(
                "stock symbol import requires stock library and symbol name",
                exit_code=1,
            )
        if stock_paths is None:
            stock_paths = discover_stock_paths()
        symbol_block = extract_stock_symbol(
            plan.symbol_source.stock_library,
            plan.symbol_source.stock_symbol,
            stock_paths,
        )
        staged_properties = parse_symbol_properties(symbol_block.text)

    if plan.footprint_link.mode == "stock":
        if not plan.footprint_link.stock_library or not plan.footprint_link.stock_footprint:
            raise ImportErrorWithExitCode(
                "stock footprint copy requires stock library and footprint name",
                exit_code=1,
            )
        if stock_paths is None:
            stock_paths = discover_stock_paths()
        staged_footprint_path = stock_footprint_path(
            plan.footprint_link.stock_library,
            plan.footprint_link.stock_footprint,
            stock_paths,
        )
        staged_footprint_name = parse_footprint_name(staged_footprint_path)
        if plan.import_3d:
            found_models, missing_models = resolve_stock_footprint_models(
                staged_footprint_path.read_text(encoding="utf-8"),
                stock_paths,
            )
            for missing_ref in missing_models:
                print(f"Warning: stock 3D model not found: {missing_ref}")
            staged_model_paths = found_models

    return StagedArtifacts(
        stage_dir=stage_dir,
        output_base=output_base,
        symbol_block=symbol_block,
        staged_symbol_path=staged_symbol_path,
        staged_properties=staged_properties,
        staged_footprint_path=staged_footprint_path,
        staged_footprint_name=staged_footprint_name,
        staged_model_paths=staged_model_paths,
        converter_result=converter_result,
    )


def _clean_text(value: str) -> str:
    return " ".join(value.split())


def enrich_plan_with_metadata(
    *,
    plan: ImportPlan,
    args: argparse.Namespace,
    artifacts: StagedArtifacts,
    ui: Prompter | None,
) -> ImportPlan:
    if not plan.import_symbol:
        return plan
    if artifacts.symbol_block is None:
        raise ImportErrorWithExitCode("staged symbol data is missing", exit_code=3)

    staged_property_map = {prop.name: prop for prop in artifacts.staged_properties}

    def staged(name: str) -> str:
        return property_value_or_blank(staged_property_map.get(name))

    part = plan.part
    suggestion = suggest_for_part(part) if part is not None else None
    mode = plan.effective_symbol_mode
    is_copied_symbol = mode in {"stock", "existing"}
    is_existing_symbol = mode == "existing"

    default_symbol_name = (
        suggestion.name
        if suggestion
        else sanitize_symbol_name(part.mpn)
        if is_copied_symbol and part and part.mpn
        else sanitize_symbol_name(artifacts.symbol_block.name)
    )
    symbol_name = sanitize_symbol_name(
        resolve_metadata_value(
            provided=args.symbol_name,
            prompt="Symbol name",
            default=default_symbol_name,
            ui=ui,
            required=True,
        )
    )

    if suggestion:
        default_value = suggestion.value
    elif symbol_name != default_symbol_name:
        default_value = symbol_name
    elif is_copied_symbol and part and part.mpn:
        default_value = part.mpn
    else:
        default_value = staged("Value")

    staged_datasheet = "" if staged("Datasheet") == "~" else staged("Datasheet")
    if is_existing_symbol:
        default_datasheet = part.datasheet_url if part else ""
        default_manufacturer = part.manufacturer if part else ""
        default_mpn = part.mpn if part else ""
        raw_description = (
            (suggestion.description if suggestion else "")
            or (part.description if part else "")
            or staged("Description")
        )
    else:
        default_datasheet = (
            (part.datasheet_url if is_copied_symbol and part else "")
            or staged_datasheet
            or (part.datasheet_url if part else "")
        )
        default_manufacturer = (part.manufacturer if part else "") or get_first_property_value(
            artifacts.staged_properties, "Manufacturer"
        )
        default_mpn = staged("MPN") or staged("Mfr. Part #") or (part.mpn if part else "")
        raw_description = (
            (suggestion.description if suggestion else "")
            or staged("Description")
            or (part.description if part else "")
        )

    part_package = "" if not part or part.package.strip() == "-" else part.package.strip()
    copied_package = staged(get_config().fields.package) if is_existing_symbol else ""
    default_package = (
        (suggestion.package if suggestion else "")
        or copied_package
        or artifacts.staged_footprint_name
        or part_package
    )

    value = resolve_metadata_value(
        provided=args.value,
        prompt="Value",
        default=default_value,
        ui=ui,
        required=False,
    )
    manufacturer = resolve_metadata_value(
        provided=args.manufacturer,
        prompt="Manufacturer",
        default=default_manufacturer,
        ui=ui,
        required=not args.field_validation_override,
    )
    datasheet = resolve_metadata_value(
        provided=args.datasheet,
        prompt="Datasheet",
        default=default_datasheet,
        ui=ui,
        required=False,
    )
    description = resolve_metadata_value(
        provided=args.description,
        prompt="Description",
        default=_clean_text(raw_description),
        ui=ui,
        required=not args.field_validation_override,
    )
    mpn = resolve_metadata_value(
        provided=args.mpn,
        prompt="MPN",
        default=default_mpn,
        ui=ui,
        required=not args.field_validation_override,
    )
    package = resolve_metadata_value(
        provided=args.package,
        prompt="Package",
        default=default_package,
        ui=ui,
        required=not args.field_validation_override,
    )
    validation_override = resolve_metadata_value(
        provided=args.field_validation_override,
        prompt="Field Validation Override reason",
        default="",
        ui=ui,
        required=False,
    )
    spice_warning_override = resolve_metadata_value(
        provided=args.spice_warning_override,
        prompt="SPICE Warning Override reason",
        default=staged(get_config().fields.spice_warning_override),
        ui=ui,
        required=False,
    )
    plan.symbol_name = symbol_name
    plan.reference = suggestion.reference if suggestion else ""
    plan.value = value
    plan.manufacturer = manufacturer
    plan.datasheet = datasheet
    plan.description = description
    plan.mpn = mpn
    plan.package = package
    plan.field_validation_override = validation_override
    plan.spice_warning_override = spice_warning_override
    return plan


def validate_plan(plan: ImportPlan, artifacts: StagedArtifacts) -> None:
    if plan.import_symbol and not plan.symbol_library:
        raise ImportErrorWithExitCode("symbol import requires a target symbol library")
    if plan.import_footprint and not plan.footprint_library:
        raise ImportErrorWithExitCode("footprint import requires a target footprint library")
    if plan.import_3d and plan.models_dir is None:
        raise ImportErrorWithExitCode("3D import requires a models directory")

    if plan.import_symbol:
        if artifacts.symbol_block is None:
            raise ImportErrorWithExitCode("staged symbol data is missing", exit_code=3)
        if plan.footprint_link.mode == "existing":
            if (
                not plan.footprint_link.existing_library
                or not plan.footprint_link.existing_footprint
            ):
                raise ImportErrorWithExitCode(
                    "existing footprint linking requires both library and footprint",
                    exit_code=1,
                )
        if not plan.field_validation_override:
            names = get_config().fields
            missing = [
                name
                for name, value in {
                    "Description": plan.description,
                    names.manufacturer: plan.manufacturer,
                    names.mpn: plan.mpn,
                    names.package: plan.package,
                }.items()
                if not value
            ]
            if missing:
                raise ImportErrorWithExitCode(
                    "missing required symbol fields: " + ", ".join(missing),
                    exit_code=1,
                )

    if plan.import_footprint and not artifacts.staged_footprint_name:
        raise ImportErrorWithExitCode("staged footprint data is missing", exit_code=3)


def apply_import_plan(
    *, plan: ImportPlan, artifacts: StagedArtifacts, ui: Prompter | None
) -> ImportRecord:
    created_symbol_lib = False
    created_footprint_lib = False

    symbol_target = symbol_library_path(plan.symbol_library) if plan.symbol_library else None
    footprint_dir = (
        footprint_library_path(plan.footprint_library) if plan.footprint_library else None
    )

    if plan.import_symbol and symbol_target is not None and not symbol_target.exists():
        create_symbol_library(symbol_target)
        created_symbol_lib = True
    if plan.import_footprint and footprint_dir is not None and not footprint_dir.exists():
        create_footprint_library(footprint_dir)
        created_footprint_lib = True
    if plan.import_3d and plan.models_dir is not None:
        plan.models_dir.mkdir(parents=True, exist_ok=True)

    imported_models: list[tuple[Path, str]] = []
    model_changes: list[FileChange] = []
    if plan.import_3d and plan.models_dir is not None:
        for staged_model in artifacts.staged_model_paths:
            destination = plan.models_dir / staged_model.name
            ensure_writable_path(
                destination=destination,
                overwrite=plan.overwrite_models,
                collision_label=f"3D model {staged_model.name}",
            )
        for staged_model in artifacts.staged_model_paths:
            destination = plan.models_dir / staged_model.name
            model_changes.append(record_file(destination))
            copy_file(
                source=staged_model,
                destination=destination,
                overwrite=plan.overwrite_models,
                collision_label=f"3D model {staged_model.name}",
            )
            imported_models.append((destination, model_reference_path(destination)))

    footprint_change = None
    if plan.import_footprint and footprint_dir is not None and artifacts.staged_footprint_path:
        footprint_destination = footprint_dir / artifacts.staged_footprint_path.name
        ensure_writable_path(
            destination=footprint_destination,
            overwrite=plan.overwrite_footprint,
            collision_label="footprint",
        )
        footprint_text = artifacts.staged_footprint_path.read_text(encoding="utf-8")
        footprint_text = rewrite_model_paths(
            footprint_text=footprint_text,
            model_reference_paths=[reference for _dest, reference in imported_models],
        )
        footprint_change = record_file(footprint_destination)
        write_footprint(
            destination=footprint_destination,
            content=footprint_text,
            overwrite=plan.overwrite_footprint,
        )

    symbol_change = None
    if plan.import_symbol and symbol_target is not None:
        if artifacts.symbol_block is None:
            raise ImportErrorWithExitCode("staged symbol data is missing", exit_code=3)
        prepared_symbol = prepare_symbol_block(
            symbol_block=rename_symbol(
                artifacts.symbol_block.text, artifacts.symbol_block.name, plan.symbol_name
            ),
            footprint_ref=plan.footprint_link.reference(
                generated_library=plan.footprint_library,
                generated_footprint=artifacts.staged_footprint_name,
            ),
            datasheet=plan.datasheet or "~",
            description=plan.description,
            manufacturer=plan.manufacturer,
            mpn=plan.mpn,
            lcsc_id=plan.lcsc_id,
            package=plan.package,
            validation_override=plan.field_validation_override,
            spice_warning_override=plan.spice_warning_override,
            value=plan.value,
            reference=plan.reference,
            jlcpcb_part_class=((plan.part.jlcpcb_part_type or "") if plan.part is not None else ""),
        )
        rendered_symbol_library = render_symbol_library_update(
            symbol_library_path=symbol_target,
            symbol_name=plan.symbol_name,
            symbol_block=prepared_symbol,
            overwrite=plan.overwrite_symbol,
        )
        validate_symbol_library_text(
            symbol_target=symbol_target,
            content=rendered_symbol_library,
            verbose=plan.verbose,
        )
        symbol_change = record_symbol(symbol_target, plan.symbol_name)
        symbol_target.write_text(rendered_symbol_library, encoding="utf-8")

    if created_symbol_lib or created_footprint_lib:
        offer_setup_kicad(ui=ui)
    return ImportRecord(
        symbol=symbol_change, footprint=footprint_change, models=tuple(model_changes)
    )


def render_summary(plan: ImportPlan, artifacts: StagedArtifacts) -> str:
    lines = [
        "Import summary:",
        f"  LCSC ID: {plan.lcsc_id}",
        f"  converter: {plan.converter_command or 'none (KiCad stock)'}",
        f"  symbol: {describe_symbol_source(plan)}",
        f"  footprint: {describe_footprint_link(plan.footprint_link)}",
        f"  3D model import: {'yes' if plan.import_3d else 'no'}",
    ]

    if plan.import_symbol:
        lines.append(f"  symbol library: {plan.symbol_library}")
        lines.append(f"  symbol name: {plan.symbol_name}")
        lines.append(f"  value: {plan.value or '~'}")
        lines.append(f"  manufacturer: {plan.manufacturer or '~'}")
        lines.append(f"  mpn: {plan.mpn or '~'}")
        lines.append(f"  datasheet: {plan.datasheet or '~'}")
        lines.append(f"  description: {plan.description or '~'}")
        lines.append(f"  package: {plan.package or '~'}")
        lines.append(f"  field override: {plan.field_validation_override or 'none'}")
        lines.append(f"  spice warning override: {plan.spice_warning_override or 'none'}")
        if plan.symbol_library:
            lines.append(
                "  will create symbol library: "
                + ("no" if symbol_library_path(plan.symbol_library).exists() else "yes")
            )
    if plan.import_footprint and plan.footprint_library:
        fp_label = (
            "target footprint library"
            if plan.footprint_link.mode == "stock"
            else "EasyEDA footprint library"
        )
        lines.append(f"  {fp_label}: {plan.footprint_library}")
        lines.append(
            "  will create footprint library: "
            + ("no" if footprint_library_path(plan.footprint_library).exists() else "yes")
        )
    if plan.import_3d and plan.models_dir is not None:
        lines.append(f"  3D model destination: {display_path(plan.models_dir)}")
    else:
        lines.append("  3D model destination: skip")

    lines.extend(
        [
            f"  overwrite symbol: {'yes' if plan.overwrite_symbol else 'no'}",
            f"  overwrite footprint: {'yes' if plan.overwrite_footprint else 'no'}",
            f"  overwrite 3D models: {'yes' if plan.overwrite_models else 'no'}",
            f"  staged symbol: {artifacts.symbol_block.name if artifacts.symbol_block else 'none'}",
            f"  staged footprint: {artifacts.staged_footprint_name or 'none'}",
            f"  staged models: {len(artifacts.staged_model_paths)}",
            f"  staging directory: {display_path(artifacts.stage_dir)}",
        ]
    )
    return "\n".join(lines)


def build_next_state(plan: ImportPlan) -> dict[str, str | bool]:
    state: dict[str, str | bool] = {
        "last_import_symbol": plan.import_symbol,
        "last_symbol_mode": plan.effective_symbol_mode,
        "last_footprint_link_mode": plan.footprint_link.mode,
    }
    if plan.symbol_library:
        state["last_symbol_lib"] = plan.symbol_library
    if plan.footprint_library:
        state["last_footprint_lib"] = plan.footprint_library
    if plan.models_dir is not None:
        state["last_models_dir"] = models_dir_state_value(plan.models_dir)
    if plan.symbol_source and plan.symbol_source.existing_library:
        state["last_existing_symbol_lib"] = plan.symbol_source.existing_library
    if plan.symbol_source and plan.symbol_source.stock_library:
        state["last_stock_symbol_lib"] = plan.symbol_source.stock_library
    if plan.footprint_link.existing_library:
        state["last_existing_footprint_lib"] = plan.footprint_link.existing_library
    if plan.footprint_link.existing_footprint:
        state["last_existing_footprint_name"] = plan.footprint_link.existing_footprint
    if plan.footprint_link.stock_library:
        state["last_stock_footprint_lib"] = plan.footprint_link.stock_library
    if plan.footprint_link.stock_footprint:
        state["last_stock_footprint_name"] = plan.footprint_link.stock_footprint
    return state


def describe_symbol_source(plan: ImportPlan) -> str:
    mode = plan.effective_symbol_mode
    if mode == "generated":
        return "EasyEDA symbol"
    if mode == "existing" and plan.symbol_source is not None:
        return (
            f"existing {plan.symbol_source.existing_library}:{plan.symbol_source.existing_symbol}"
        )
    if mode == "stock" and plan.symbol_source is not None:
        return f"KiCad stock {plan.symbol_source.stock_library}:{plan.symbol_source.stock_symbol}"
    return "none"


def describe_footprint_link(choice: FootprintLinkChoice) -> str:
    if choice.mode == "generated":
        return "EasyEDA footprint"
    if choice.mode == "existing":
        return f"existing {choice.existing_library}:{choice.existing_footprint}"
    if choice.mode == "stock":
        return f"KiCad stock {choice.stock_library}:{choice.stock_footprint}"
    return "none"


def resolve_import_flag(
    *,
    explicit: bool | None,
    ui: Prompter | None,
    prompt: str,
    default: bool,
) -> bool:
    if explicit is not None:
        return explicit
    if ui is None:
        return default
    return ui.yes_no(prompt, default=default)


def resolve_symbol_source_choice(
    *,
    args: argparse.Namespace,
    state: dict[str, object],
    ui: Prompter | None,
    category_library: str | None = None,
    get_stock_paths: Callable[[], StockPaths] = discover_stock_paths,
) -> SymbolSourceChoice:
    while True:
        mode = resolve_symbol_mode(args=args, state=state, ui=ui)
        if mode == "existing":
            default_lib = first_existing(
                [
                    category_library,
                    get_state_str(state, "last_existing_symbol_lib"),
                    get_state_str(state, "last_symbol_lib"),
                ],
                list_symbol_libraries(),
            )
            while True:
                try:
                    library = resolve_existing_symbol_library(
                        provided=getattr(args, "existing_symbol_lib", None),
                        default=default_lib,
                        ui=ui,
                        allow_back=True,
                    )
                except BackNavigation:
                    break
                default_lib = library
                try:
                    symbol_name = resolve_existing_symbol_name(
                        library=library,
                        provided=getattr(args, "existing_symbol", None),
                        ui=ui,
                        allow_back=True,
                    )
                except BackNavigation:
                    continue
                return SymbolSourceChoice(
                    mode="existing",
                    existing_library=library,
                    existing_symbol=symbol_name,
                )
            continue
        if mode == "stock":
            paths = get_stock_paths()
            default_lib = get_state_str(state, "last_stock_symbol_lib")
            while True:
                try:
                    library = resolve_stock_symbol_library(
                        provided=getattr(args, "stock_symbol_lib", None),
                        default=default_lib,
                        paths=paths,
                        ui=ui,
                        allow_back=True,
                    )
                except BackNavigation:
                    break
                default_lib = library
                try:
                    symbol_name = resolve_stock_symbol_name(
                        library=library,
                        provided=getattr(args, "stock_symbol", None),
                        paths=paths,
                        ui=ui,
                        allow_back=True,
                    )
                except BackNavigation:
                    continue
                return SymbolSourceChoice(
                    mode="stock",
                    stock_library=library,
                    stock_symbol=symbol_name,
                )
            continue
        return SymbolSourceChoice(mode=mode)


def resolve_existing_symbol_library(
    *,
    provided: str | None,
    default: str | None,
    ui: Prompter | None,
    allow_back: bool = False,
) -> str:
    if provided:
        return normalize_library_name(provided)
    if ui is None:
        raise ImportErrorWithExitCode(
            "--existing-symbol-lib is required for existing repo symbol copy",
            exit_code=1,
        )
    available = list_symbol_libraries()
    return ui.select(
        title="Select existing repo symbol library",
        options=options_from_values(available),
        default_value=default if default in available else None,
        preview=lambda option: list_library_symbols(option.value),
        allow_back=allow_back,
    ).value


def _preview_cache_dir() -> Path:
    return get_config().tmp_path / ".preview-cache"


def resolve_existing_symbol_name(
    *,
    library: str,
    provided: str | None,
    ui: Prompter | None,
    allow_back: bool = False,
) -> str:
    available = list_library_symbols(library)
    if provided:
        value = provided.strip()
        if value not in available:
            raise ImportErrorWithExitCode(
                f"existing symbol {value} not found in {library}",
                exit_code=1,
            )
        return value
    if ui is None:
        raise ImportErrorWithExitCode(
            "--existing-symbol is required for existing repo symbol copy",
            exit_code=1,
        )
    lib_path = symbol_library_path(library)
    cache_dir = _preview_cache_dir()
    return ui.select(
        title=f"Select existing repo symbol in {library}",
        options=options_from_values(available),
        detail=lambda option: symbol_preview_lines(lib_path, option.value),
        image_preview=lambda option: render_symbol_png(lib_path, option.value, cache_dir),
        allow_back=allow_back,
    ).value


def resolve_symbol_mode(
    *,
    args: argparse.Namespace,
    state: dict[str, object],
    ui: Prompter | None,
) -> SymbolMode:
    explicit_source = getattr(args, "symbol_source", None)
    existing_hint = bool(
        getattr(args, "existing_symbol_lib", None) or getattr(args, "existing_symbol", None)
    )
    stock_hint = bool(
        getattr(args, "stock_symbol_lib", None) or getattr(args, "stock_symbol", None)
    )
    if explicit_source is not None:
        mode = parse_symbol_mode(explicit_source)
        if mode != "none" and args.no_symbol:
            raise ImportErrorWithExitCode(
                f"--symbol-source {mode} conflicts with --no-symbol", exit_code=1
            )
    elif args.no_symbol:
        if stock_hint:
            raise ImportErrorWithExitCode(
                "--stock-symbol-lib/--stock-symbol conflicts with --no-symbol", exit_code=1
            )
        if existing_hint:
            raise ImportErrorWithExitCode(
                "--existing-symbol-lib/--existing-symbol conflicts with --no-symbol", exit_code=1
            )
        mode = "none"
    elif existing_hint:
        mode = "existing"
    elif stock_hint:
        mode = "stock"
    elif ui is not None:
        default_mode = get_state_str(state, "last_symbol_mode")
        if default_mode is None:
            default_mode = "generated" if state_bool(state, "last_import_symbol", True) else "none"
        options = [SelectionOption("generated", "Import the EasyEDA symbol")]
        if list_symbol_libraries():
            options.append(SelectionOption("existing", "Copy an existing repo symbol"))
        options.append(SelectionOption("stock", "Copy a KiCad stock symbol"))
        options.append(SelectionOption("none", "No symbol"))
        mode = parse_symbol_mode(
            ui.select(
                title="Symbol",
                options=options,
                default_value=default_mode,
            ).value
        )
    else:
        mode = "generated"
    return mode


def parse_symbol_mode(value: str) -> SymbolMode:
    if value in get_args(SymbolMode):
        return cast(SymbolMode, value)
    raise ImportErrorWithExitCode(f"unknown symbol mode: {value}", exit_code=1)


def resolve_stock_symbol_library(
    *,
    provided: str | None,
    default: str | None,
    paths: StockPaths,
    ui: Prompter | None,
    allow_back: bool = False,
) -> str:
    available = list_stock_symbol_libraries(paths)
    if provided:
        value = provided.removesuffix(".kicad_sym").strip()
        if value not in available:
            raise ImportErrorWithExitCode(f"stock symbol library not found: {value}", exit_code=1)
        return value
    if ui is None:
        raise ImportErrorWithExitCode(
            "--stock-symbol-lib is required for stock symbol import", exit_code=1
        )
    return ui.select(
        title="Select KiCad stock symbol library",
        options=options_from_values(available),
        default_value=default if default in available else None,
        allow_back=allow_back,
    ).value


def resolve_stock_symbol_name(
    *,
    library: str,
    provided: str | None,
    paths: StockPaths,
    ui: Prompter | None,
    allow_back: bool = False,
) -> str:
    available = list_stock_symbols(library, paths)
    if provided:
        value = provided.strip()
        if value not in available:
            raise ImportErrorWithExitCode(
                f"stock symbol {value} not found in {library}", exit_code=1
            )
        return value
    if ui is None:
        raise ImportErrorWithExitCode(
            "--stock-symbol is required for stock symbol import", exit_code=1
        )
    assert paths.symbol_dir is not None
    lib_path = paths.symbol_dir / f"{library}.kicad_sym"
    cache_dir = _preview_cache_dir()
    return ui.select(
        title=f"Select KiCad stock symbol in {library}",
        options=options_from_values(available),
        detail=lambda option: symbol_preview_lines(lib_path, option.value),
        image_preview=lambda option: render_symbol_png(lib_path, option.value, cache_dir),
        allow_back=allow_back,
    ).value


def resolve_footprint_link_choice(
    *,
    args: argparse.Namespace,
    state: dict[str, object],
    ui: Prompter | None,
    import_symbol: bool,
    symbol_library: str | None,
    get_stock_paths: Callable[[], StockPaths] = discover_stock_paths,
    stock_footprint_hint: tuple[str, str] | None = None,
) -> FootprintLinkChoice:
    while True:
        mode = resolve_footprint_mode(args=args, state=state, ui=ui, import_symbol=import_symbol)
        if mode == "existing":
            default_lib = first_existing(
                [symbol_library, get_state_str(state, "last_existing_footprint_lib")],
                list_footprint_libraries(),
            )
            while True:
                try:
                    library = resolve_existing_footprint_library(
                        provided=args.existing_footprint_lib,
                        default=default_lib,
                        ui=ui,
                        allow_back=True,
                    )
                except BackNavigation:
                    break
                default_lib = library
                try:
                    footprint = resolve_existing_footprint_name(
                        library=library,
                        provided=args.existing_footprint,
                        default=get_state_str(state, "last_existing_footprint_name"),
                        ui=ui,
                        allow_back=True,
                    )
                except BackNavigation:
                    continue
                return FootprintLinkChoice(
                    mode=mode,
                    existing_library=library,
                    existing_footprint=footprint,
                )
            continue
        if mode == "stock":
            paths = get_stock_paths()
            hint_lib = stock_footprint_hint[0] if stock_footprint_hint else None
            hint_fp = stock_footprint_hint[1] if stock_footprint_hint else None
            default_lib = hint_lib or get_state_str(state, "last_stock_footprint_lib")
            while True:
                try:
                    library = resolve_stock_footprint_library(
                        provided=getattr(args, "stock_footprint_lib", None),
                        default=default_lib,
                        paths=paths,
                        ui=ui,
                        allow_back=True,
                    )
                except BackNavigation:
                    break
                default_lib = library
                default_fp = (
                    hint_fp
                    if hint_lib == library and hint_fp
                    else get_state_str(state, "last_stock_footprint_name")
                )
                try:
                    footprint = resolve_stock_footprint_name(
                        library=library,
                        provided=getattr(args, "stock_footprint", None),
                        default=default_fp,
                        paths=paths,
                        ui=ui,
                        allow_back=True,
                    )
                except BackNavigation:
                    continue
                return FootprintLinkChoice(
                    mode=mode,
                    stock_library=library,
                    stock_footprint=footprint,
                )
            continue
        return FootprintLinkChoice(mode=mode)


def resolve_stock_footprint_library(
    *,
    provided: str | None,
    default: str | None,
    paths: StockPaths,
    ui: Prompter | None,
    allow_back: bool = False,
) -> str:
    available = list_stock_footprint_libraries(paths)
    if provided:
        value = provided.removesuffix(".pretty").strip()
        if value not in available:
            raise ImportErrorWithExitCode(
                f"stock footprint library not found: {value}", exit_code=1
            )
        return value
    if ui is None:
        raise ImportErrorWithExitCode(
            "--stock-footprint-lib is required for stock footprint copy", exit_code=1
        )
    return ui.select(
        title="Select KiCad stock footprint library",
        options=options_from_values(available),
        default_value=default if default in available else None,
        allow_back=allow_back,
    ).value


def resolve_stock_footprint_name(
    *,
    library: str,
    provided: str | None,
    default: str | None,
    paths: StockPaths,
    ui: Prompter | None,
    allow_back: bool = False,
) -> str:
    available = list_stock_footprints(library, paths)
    if provided:
        value = provided.removesuffix(".kicad_mod").strip()
        if value not in available:
            raise ImportErrorWithExitCode(
                f"stock footprint {value} not found in {library}", exit_code=1
            )
        return value
    if ui is None:
        raise ImportErrorWithExitCode(
            "--stock-footprint is required for stock footprint copy", exit_code=1
        )
    assert paths.footprint_dir is not None
    fp_dir = paths.footprint_dir / f"{library}.pretty"
    cache_dir = _preview_cache_dir()
    return ui.select(
        title=f"Select KiCad stock footprint in {library}",
        options=options_from_values(available),
        default_value=default if default in available else None,
        detail=lambda option: footprint_preview_lines(fp_dir / f"{option.value}.kicad_mod"),
        image_preview=lambda option: render_footprint_png(fp_dir, option.value, cache_dir),
        allow_back=allow_back,
    ).value


def resolve_footprint_mode(
    *,
    args: argparse.Namespace,
    state: dict[str, object],
    ui: Prompter | None,
    import_symbol: bool,
) -> FootprintMode:
    stock_hint = bool(
        getattr(args, "stock_footprint_lib", None) or getattr(args, "stock_footprint", None)
    )
    if args.footprint_link_mode is not None:
        mode = parse_footprint_mode(args.footprint_link_mode)
        if mode in {"generated", "stock"} and args.no_footprint:
            raise ImportErrorWithExitCode(
                f"--footprint-link-mode {mode} conflicts with --no-footprint", exit_code=1
            )
    elif args.no_footprint:
        if stock_hint:
            raise ImportErrorWithExitCode(
                "--stock-footprint-lib/--stock-footprint conflicts with --no-footprint",
                exit_code=1,
            )
        mode = "none"
    elif stock_hint:
        mode = "stock"
    elif ui is not None:
        options = [SelectionOption("generated", "Import the EasyEDA footprint")]
        if import_symbol:
            options.append(SelectionOption("existing", "Link an existing repo footprint"))
        options.append(SelectionOption("stock", "Copy a KiCad stock footprint"))
        options.append(SelectionOption("none", "No footprint"))
        mode = parse_footprint_mode(
            ui.select(
                title="Footprint",
                options=options,
                default_value=get_state_str(state, "last_footprint_link_mode"),
            ).value
        )
    else:
        mode = "generated"

    if mode == "existing" and not import_symbol:
        raise ImportErrorWithExitCode(
            "an existing footprint link requires a symbol import", exit_code=1
        )
    return mode


def parse_footprint_mode(value: str) -> FootprintMode:
    if value in get_args(FootprintMode):
        return cast(FootprintMode, value)
    raise ImportErrorWithExitCode(f"unknown footprint mode: {value}", exit_code=1)


def first_existing(candidates: list[str | None], existing: list[str]) -> str | None:
    """Return the first candidate that names an existing library, or None."""
    return next((name for name in candidates if name and name in existing), None)


def resolve_existing_footprint_library(
    *,
    provided: str | None,
    default: str | None,
    ui: Prompter | None,
    allow_back: bool = False,
) -> str:
    if provided:
        return normalize_library_name(provided)
    if ui is None:
        raise ImportErrorWithExitCode(
            "--existing-footprint-lib is required for existing footprint linking",
            exit_code=1,
        )
    options = options_from_values(list_footprint_libraries())
    return ui.select(
        title="Select existing footprint library",
        options=options,
        default_value=default,
        preview=lambda option: list_library_footprints(option.value),
        allow_back=allow_back,
    ).value


def resolve_existing_footprint_name(
    *,
    library: str,
    provided: str | None,
    default: str | None,
    ui: Prompter | None,
    allow_back: bool = False,
) -> str:
    existing_footprints = list_library_footprints(library)
    if provided:
        if provided not in existing_footprints:
            raise ImportErrorWithExitCode(
                f"existing footprint {provided} not found in {library}",
                exit_code=1,
            )
        return provided
    if ui is None:
        raise ImportErrorWithExitCode(
            "--existing-footprint is required for existing footprint linking",
            exit_code=1,
        )
    options = options_from_values(existing_footprints)
    fp_dir = footprint_library_path(library)
    cache_dir = _preview_cache_dir()
    return ui.select(
        title=f"Select existing footprint in {library}",
        options=options,
        default_value=default if default in existing_footprints else None,
        detail=lambda option: footprint_preview_lines(fp_dir / f"{option.value}.kicad_mod"),
        image_preview=lambda option: render_footprint_png(fp_dir, option.value, cache_dir),
        allow_back=allow_back,
    ).value


def resolve_library_choice(
    *,
    provided: str | None,
    prompt_title: str,
    existing: list[str],
    default: str | None,
    ui: Prompter | None,
    create_label: str,
    preview: Callable[[str], list[str]],
) -> str:
    if provided:
        return normalize_library_name(provided)
    if ui is None:
        raise ImportErrorWithExitCode(
            f"missing required selection for {prompt_title.lower()}",
            exit_code=1,
        )
    options = options_from_values(existing)
    options.append(SelectionOption("__create__", create_label))
    selected = ui.select(
        title=prompt_title,
        options=options,
        default_value=default if default in existing else None,
        preview=lambda option: preview(option.value) if option.value in existing else [],
    )
    if selected.value != "__create__":
        return selected.value
    while True:
        prefix = get_config().library_prefix
        candidate = ui.text(f"New library name ({prefix}_<Category>): ").strip()
        try:
            return normalize_library_name(candidate)
        except ImportErrorWithExitCode as err:
            print(err)


def resolve_models_dir(provided: str | None, default: str, ui: Prompter | None) -> Path:
    raw_value = provided
    if not raw_value and ui is not None:
        response = ui.text(f"3D model directory [{default}]: ").strip()
        raw_value = response or default
    if not raw_value:
        raw_value = default
    path = Path(raw_value)
    if not path.is_absolute():
        path = (get_config().repo_root / path).resolve()
    return path


def resolve_text_value(
    provided: str | None,
    prompt: str,
    ui: Prompter | None,
    allow_blank: bool,
) -> str:
    if provided is not None:
        return provided
    if ui is None:
        raise ImportErrorWithExitCode(f"missing required value for {prompt.lower()}", exit_code=1)
    while True:
        response = ui.text(f"{prompt}: ")
        if response or allow_blank:
            return response
        print(f"{prompt} is required.")


def resolve_metadata_value(
    provided: str | None,
    prompt: str,
    default: str,
    ui: Prompter | None,
    required: bool,
) -> str:
    if provided is not None:
        return provided.strip()
    if ui is None:
        return default.strip()
    prompt_suffix = " (leave blank to skip)" if not required and not default else ""
    while True:
        response = ui.text(
            f"{prompt}{prompt_suffix}" + (f" [{default}]" if default else "") + ": "
        ).strip()
        if response:
            return response
        if default:
            return default.strip()
        if not required:
            return ""
        print(f"{prompt} is required.")


def normalize_lcsc_id(raw_value: str) -> LcscId:
    """Validate and normalise a raw LCSC ID from user input.

    Args:
        raw_value: raw string entered by the user (whitespace-stripped before validation).

    Returns:
        Validated, uppercase ``LcscId``.

    Raises:
        ImportErrorWithExitCode: if the value is not a valid LCSC ID.
    """
    try:
        return parse_lcsc_id(raw_value.strip())
    except ValueError as err:
        raise ImportErrorWithExitCode(str(err), exit_code=1) from err


def reset_stage_dir(stage_dir: Path) -> None:
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    stage_dir.mkdir(parents=True, exist_ok=True)


def offer_setup_kicad(ui: Prompter | None) -> None:
    if ui is not None:
        should_run = ui.yes_no("New libraries were created. Run partsmith setup now?", default=True)
        if not should_run:
            print("Run partsmith setup to refresh KiCad library setup.")
            return

    try:
        register_libraries(get_config(), default_config_dir(KICAD_VERSION))
    except FileNotFoundError as err:
        raise ImportErrorWithExitCode(f"partsmith setup failed: {err}") from err
    print(
        "KiCad library setup refreshed. Restart KiCad if new libraries do not appear immediately."
    )


def state_bool(state: dict[str, object], key: str, default: bool) -> bool:
    value = state.get(key)
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if str(value).lower() in {"true", "1", "yes"}:
        return True
    if str(value).lower() in {"false", "0", "no"}:
        return False
    return default
