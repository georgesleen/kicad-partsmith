"""Discovery and extraction of KiCad stock symbols, footprints, and 3D models."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .errors import ImportErrorWithExitCode
from .kicad_setup import KICAD_VERSION, default_config_dir
from .paths import block_depth_delta
from .symbols import (
    SymbolBlock,
    find_symbol_property_insert_index,
    parse_property_block,
    parse_symbol_properties,
    parse_top_level_symbols,
    rename_symbol,
)

_WRAPPER_VAR_RE = re.compile(
    r"""KICAD\d+_(SYMBOL|FOOTPRINT|3DMODEL)_DIR\s*=\s*(?:\$\{[^}-]*-)?['"]?([^'"}\n]+)['"]?\}?"""
)
_TOP_LEVEL_SYMBOL_FAST_RE = re.compile(r'^(?:\t|  )\(symbol "([^"]+)"', re.MULTILINE)
_EXTENDS_RE = re.compile(r'^\(extends\s+"([^"]+)"\)$')
_MODEL_PATH_RE = re.compile(r'^\s*\(model\s+"([^"]+)"')
_STOCK_MODEL_VAR_RE = re.compile(r"\$\{(?:KICAD\d+_3DMODEL_DIR|KISYS3DMOD)\}")
_SIBLING_MODEL_SUFFIXES = (".stpZ", ".step", ".stp", ".wrl")


@dataclass(frozen=True)
class StockPaths:
    """Resolved directories for KiCad's installed stock libraries."""

    symbol_dir: Path | None = None
    footprint_dir: Path | None = None
    model_dir: Path | None = None


def _major_version(version: str) -> str:
    return version.split(".", 1)[0]


def _candidate_var_names(kind: str, kicad_version: str) -> list[str]:
    major = _major_version(kicad_version)
    majors = [major] + [m for m in ("10", "9", "8", "7") if m != major]
    names = [f"KICAD{m}_{kind}_DIR" for m in majors]
    if kind == "3DMODEL":
        names.append("KISYS3DMOD")
    return names


def _load_kicad_common_vars(kicad_config_dir: Path) -> dict[str, str]:
    json_file = kicad_config_dir / "kicad_common.json"
    if not json_file.is_file():
        return {}
    try:
        data = json.loads(json_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    environment = data.get("environment")
    if not isinstance(environment, dict):
        return {}
    env_vars = environment.get("vars")
    if not isinstance(env_vars, dict):
        return {}
    return {k: v for k, v in env_vars.items() if isinstance(k, str) and isinstance(v, str)}


def _parse_wrapper_script_vars(binary_path: Path | None) -> dict[str, Path]:
    """Extract KICAD*_*_DIR paths from a shell wrapper script (e.g. NixOS)."""
    if binary_path is None:
        return {}
    try:
        resolved = binary_path.resolve()
        if not resolved.is_file() or resolved.stat().st_size > 65536:
            return {}
        raw = resolved.read_bytes()
    except OSError:
        return {}
    if not raw.startswith(b"#!"):
        return {}
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {}
    found: dict[str, Path] = {}
    for match in _WRAPPER_VAR_RE.finditer(text):
        kind = match.group(1)
        path = Path(match.group(2).strip())
        if kind not in found and path.is_dir():
            found[kind] = path
    return found


def _standard_stock_roots(kicad_version: str) -> list[Path]:
    if sys.platform == "darwin":
        return [Path("/Applications/KiCad/KiCad.app/Contents/SharedSupport")]
    if sys.platform == "win32":
        program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        return [
            program_files / "KiCad" / kicad_version / "share" / "kicad",
            program_files / "KiCad" / "share" / "kicad",
        ]
    return [Path("/usr/share/kicad"), Path("/usr/local/share/kicad")]


def _first_existing_dir(candidates: list[Path]) -> Path | None:
    for path in candidates:
        if path.is_dir():
            return path
    return None


def discover_stock_paths(
    *,
    kicad_version: str = KICAD_VERSION,
    env: Mapping[str, str] | None = None,
    kicad_config_dir: Path | None = None,
    kicad_bin: Path | None = None,
) -> StockPaths:
    """Locate KiCad's installed stock symbol, footprint, and 3D model directories."""
    environ = os.environ if env is None else env
    config_dir = default_config_dir(kicad_version) if kicad_config_dir is None else kicad_config_dir
    common_vars = _load_kicad_common_vars(config_dir)

    wrapper_vars: dict[str, Path] = {}
    if kicad_bin is not None:
        wrapper_vars = _parse_wrapper_script_vars(kicad_bin)
    else:
        for exe in ("kicad", "kicad-cli"):
            located = shutil.which(exe)
            if located:
                wrapper_vars = _parse_wrapper_script_vars(Path(located))
                if wrapper_vars:
                    break

    roots = _standard_stock_roots(kicad_version)
    subdirs = {"SYMBOL": "symbols", "FOOTPRINT": "footprints", "3DMODEL": "3dmodels"}

    def resolve_kind(kind: str) -> Path | None:
        candidates: list[Path] = []
        for var_name in _candidate_var_names(kind, kicad_version):
            if val := environ.get(var_name):
                candidates.append(Path(val))
        for var_name in _candidate_var_names(kind, kicad_version):
            if val := common_vars.get(var_name):
                candidates.append(Path(val))
        if kind in wrapper_vars:
            candidates.append(wrapper_vars[kind])
        subdir = subdirs[kind]
        candidates.extend(root / subdir for root in roots)
        return _first_existing_dir(candidates)

    return StockPaths(
        symbol_dir=resolve_kind("SYMBOL"),
        footprint_dir=resolve_kind("FOOTPRINT"),
        model_dir=resolve_kind("3DMODEL"),
    )


def require_stock_symbol_dir(paths: StockPaths) -> Path:
    if paths.symbol_dir is None or not paths.symbol_dir.is_dir():
        raise ImportErrorWithExitCode(
            "KiCad stock symbol directory not found; set KICAD10_SYMBOL_DIR or install KiCad",
            exit_code=1,
        )
    return paths.symbol_dir


def require_stock_footprint_dir(paths: StockPaths) -> Path:
    if paths.footprint_dir is None or not paths.footprint_dir.is_dir():
        raise ImportErrorWithExitCode(
            "KiCad stock footprint directory not found; set KICAD10_FOOTPRINT_DIR or install KiCad",
            exit_code=1,
        )
    return paths.footprint_dir


def list_stock_symbol_libraries(paths: StockPaths) -> list[str]:
    """Return sorted stock symbol library names (without ``.kicad_sym``)."""
    symbol_dir = require_stock_symbol_dir(paths)
    return sorted(path.stem for path in symbol_dir.glob("*.kicad_sym"))


def list_stock_symbols(library: str, paths: StockPaths) -> list[str]:
    """Return top-level symbol names in a KiCad stock symbol library."""
    symbol_dir = require_stock_symbol_dir(paths)
    lib_path = symbol_dir / f"{library}.kicad_sym"
    if not lib_path.is_file():
        raise ImportErrorWithExitCode(
            f"stock symbol library not found: {library}",
            exit_code=1,
        )
    text = lib_path.read_text(encoding="utf-8")
    fast_matches = _TOP_LEVEL_SYMBOL_FAST_RE.findall(text)
    if fast_matches:
        return fast_matches
    return [block.name for block in parse_top_level_symbols(text)]


def list_stock_footprint_libraries(paths: StockPaths) -> list[str]:
    """Return sorted stock footprint library names (without ``.pretty``)."""
    footprint_dir = require_stock_footprint_dir(paths)
    return sorted(path.stem for path in footprint_dir.glob("*.pretty") if path.is_dir())


def list_stock_footprints(library: str, paths: StockPaths) -> list[str]:
    """Return sorted footprint names in a KiCad stock footprint library."""
    footprint_dir = require_stock_footprint_dir(paths)
    lib_dir = footprint_dir / f"{library}.pretty"
    if not lib_dir.is_dir():
        raise ImportErrorWithExitCode(
            f"stock footprint library not found: {library}",
            exit_code=1,
        )
    return sorted(path.stem for path in lib_dir.glob("*.kicad_mod"))


def stock_footprint_path(library: str, footprint_name: str, paths: StockPaths) -> Path:
    """Return the path to a KiCad stock ``.kicad_mod`` file."""
    footprint_dir = require_stock_footprint_dir(paths)
    fp_path = footprint_dir / f"{library}.pretty" / f"{footprint_name}.kicad_mod"
    if not fp_path.is_file():
        raise ImportErrorWithExitCode(
            f"stock footprint {footprint_name} not found in {library}",
            exit_code=1,
        )
    return fp_path


def _find_extends_parent(symbol_text: str) -> str | None:
    depth = 0
    for line in symbol_text.splitlines():
        stripped = line.strip()
        if depth == 1:
            match = _EXTENDS_RE.match(stripped)
            if match:
                return match.group(1)
        depth += block_depth_delta(line)
    return None


def _extract_raw_property_blocks(symbol_text: str) -> list[tuple[str, list[str]]]:
    lines = symbol_text.splitlines(keepends=True)
    result: list[tuple[str, list[str]]] = []
    index = 0
    depth = 0
    while index < len(lines):
        line = lines[index]
        if depth == 1 and line.strip().startswith("(property"):
            prop, end_index = parse_property_block(lines, index)
            result.append((prop.name, lines[prop.start : end_index]))
            index = end_index
            continue
        depth += block_depth_delta(line)
        index += 1
    return result


def _overlay_properties(base_text: str, child_properties: list[tuple[str, list[str]]]) -> str:
    updated = base_text
    for prop_name, prop_lines in child_properties:
        lines = updated.splitlines(keepends=True)
        existing = [prop for prop in parse_symbol_properties(updated) if prop.name == prop_name]
        if existing:
            first_start = existing[0].start
            for prop in reversed(existing):
                del lines[prop.start : prop.end]
            lines[first_start:first_start] = prop_lines
        else:
            insert_index = find_symbol_property_insert_index(lines)
            lines[insert_index:insert_index] = prop_lines
        updated = "".join(lines)
    return updated


def _resolve_symbol_block(
    symbol_name: str,
    by_name: dict[str, SymbolBlock],
    seen: set[str],
) -> SymbolBlock:
    if symbol_name in seen:
        raise ImportErrorWithExitCode(
            f"cyclic symbol inheritance involving {symbol_name}",
            exit_code=3,
        )
    block = by_name.get(symbol_name)
    if block is None:
        raise ImportErrorWithExitCode(
            f"stock symbol {symbol_name} not found",
            exit_code=1,
        )
    parent_name = _find_extends_parent(block.text)
    if parent_name is None:
        return block

    parent = _resolve_symbol_block(parent_name, by_name, seen | {symbol_name})
    renamed_parent = rename_symbol(parent.text, parent.name, block.name)
    child_props = _extract_raw_property_blocks(block.text)
    merged_text = _overlay_properties(renamed_parent, child_props)
    return SymbolBlock(name=block.name, start=block.start, end=block.end, text=merged_text)


def extract_symbol_from_file(
    lib_path: Path,
    symbol_name: str,
    *,
    label: str = "stock",
) -> SymbolBlock:
    """Extract a standalone symbol block from a ``.kicad_sym`` file.

    If the symbol uses ``(extends "Parent")``, the parent's graphics and pins
    are merged in so the returned block can be copied into another library.
    """
    if not lib_path.is_file():
        raise ImportErrorWithExitCode(
            f"{label} symbol library not found: {lib_path.stem}",
            exit_code=1,
        )
    symbols = parse_top_level_symbols(lib_path.read_text(encoding="utf-8"))
    by_name = {sym.name: sym for sym in symbols}
    if symbol_name not in by_name:
        raise ImportErrorWithExitCode(
            f"{label} symbol {symbol_name} not found in {lib_path.stem}",
            exit_code=1,
        )
    return _resolve_symbol_block(symbol_name, by_name, set())


def extract_stock_symbol(library: str, symbol_name: str, paths: StockPaths) -> SymbolBlock:
    """Extract a standalone symbol block from a KiCad stock symbol library.

    If the symbol uses ``(extends "Parent")``, the parent's graphics and pins
    are merged in so the returned block can be copied into another library.
    """
    symbol_dir = require_stock_symbol_dir(paths)
    return extract_symbol_from_file(symbol_dir / f"{library}.kicad_sym", symbol_name, label="stock")


def resolve_stock_footprint_models(
    footprint_text: str,
    paths: StockPaths,
) -> tuple[list[Path], list[str]]:
    """Resolve ``(model "...")`` references in a stock footprint to files on disk.

    Returns:
        ``(found_paths, missing_references)``.
    """
    found: list[Path] = []
    missing: list[str] = []
    for line in footprint_text.splitlines():
        match = _MODEL_PATH_RE.match(line)
        if not match:
            continue
        raw_ref = match.group(1)
        resolved = _resolve_model_reference(raw_ref, paths.model_dir)
        if resolved is not None:
            found.append(resolved)
        else:
            missing.append(raw_ref)
    return found, missing


def _resolve_model_reference(raw_ref: str, model_dir: Path | None) -> Path | None:
    if _STOCK_MODEL_VAR_RE.search(raw_ref):
        if model_dir is None:
            return None
        expanded = _STOCK_MODEL_VAR_RE.sub(model_dir.as_posix(), raw_ref)
        candidate = Path(expanded)
    else:
        candidate = Path(raw_ref)

    if candidate.is_file():
        return candidate
    if candidate.parent.is_dir():
        for suffix in _SIBLING_MODEL_SUFFIXES:
            sibling = candidate.with_suffix(suffix)
            if sibling.is_file():
                return sibling
    return None


def parse_footprint_reference(ref: str) -> tuple[str, str] | None:
    """Split ``Library:Footprint`` into ``(Library, Footprint)``, or ``None``."""
    stripped = ref.strip()
    if ":" not in stripped:
        return None
    library, footprint = stripped.split(":", 1)
    if not library or not footprint:
        return None
    return library, footprint
