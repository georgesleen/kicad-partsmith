"""Sync JLCPCB Basic/Extended annotations across KiCad symbol libraries."""

from __future__ import annotations

import argparse
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from .config import get_config
from .lcsc_api import fetch_jlcpcb_info
from .symbols import (
    apply_jlcpcb_class,
    get_first_property_value,
    parse_symbol_properties,
    parse_top_level_symbols,
)
from .types import LcscId

LCSC_ID_RE = re.compile(r"^C\d+$")

LookupFn = Callable[[LcscId], tuple[str | None, int | None]]


@dataclass
class SyncStats:
    files_changed: int = 0
    symbols_updated: int = 0
    basic_count: int = 0
    extended_count: int = 0
    skipped_no_lcsc: int = 0
    unknown_lcsc: int = 0


def sync_library_files(
    paths: list[Path],
    *,
    lookup: LookupFn = fetch_jlcpcb_info,
    dry_run: bool = False,
    max_workers: int = 8,
) -> SyncStats:
    """Annotate all symbols in *paths* with their live JLCPCB Basic/Extended class."""
    names = get_config().fields
    stats = SyncStats()

    # Collect unique valid LCSC IDs across all target files first.
    file_texts: dict[Path, str] = {}
    unique_ids: set[LcscId] = set()
    for path in paths:
        text = path.read_text(encoding="utf-8")
        file_texts[path] = text
        for sym in parse_top_level_symbols(text):
            props = parse_symbol_properties(sym.text)
            raw_id = get_first_property_value(props, names.lcsc_id).strip().upper()
            if LCSC_ID_RE.match(raw_id):
                unique_ids.add(LcscId(raw_id))

    jlc_classes: dict[str, str | None] = {}
    if unique_ids:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(unique_ids))) as pool:
            futures = {cid: pool.submit(lookup, cid) for cid in sorted(unique_ids)}
            for cid, fut in futures.items():
                part_type, _stock = fut.result()
                jlc_classes[str(cid)] = part_type

    for path, text in file_texts.items():
        lines = text.splitlines(keepends=True)
        symbols = parse_top_level_symbols(text)
        if not symbols:
            continue

        out_chunks: list[str] = []
        cursor = 0
        file_changed = False

        for sym in symbols:
            out_chunks.extend(lines[cursor : sym.start])
            props = parse_symbol_properties(sym.text)
            raw_id = get_first_property_value(props, names.lcsc_id).strip().upper()
            if not LCSC_ID_RE.match(raw_id):
                stats.skipped_no_lcsc += 1
                out_chunks.append(sym.text)
                cursor = sym.end
                continue

            part_type = jlc_classes.get(raw_id)
            if part_type not in {"Basic", "Extended"}:
                stats.unknown_lcsc += 1
                out_chunks.append(sym.text)
                cursor = sym.end
                continue

            if part_type == "Basic":
                stats.basic_count += 1
            else:
                stats.extended_count += 1

            updated_block = apply_jlcpcb_class(sym.text, part_type)
            if updated_block != sym.text:
                stats.symbols_updated += 1
                file_changed = True
            out_chunks.append(updated_block)
            cursor = sym.end

        out_chunks.extend(lines[cursor:])
        if file_changed:
            stats.files_changed += 1
            if not dry_run:
                path.write_text("".join(out_chunks), encoding="utf-8")

    return stats


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="partsmith jlc-sync",
        description=(
            "Query JLCPCB for every symbol with an LCSC ID and update its hidden "
            "'JLCPCB Part Class' property and Description tag (JLC Basic / JLC Extended)."
        ),
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="Optional .kicad_sym file(s) to sync; defaults to all repo symbol libraries.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would change without modifying any files.",
    )
    args = parser.parse_args(argv)

    cfg = get_config()
    if args.paths:
        target_paths = [Path(p).resolve() for p in args.paths]
    else:
        target_paths = sorted(cfg.symbol_path.glob("*.kicad_sym"))

    stats = sync_library_files(target_paths, dry_run=args.dry_run)
    prefix = "[dry-run] " if args.dry_run else ""
    print(
        f"{prefix}Synced {len(target_paths)} file(s): "
        f"{stats.symbols_updated} symbol(s) updated across {stats.files_changed} file(s) "
        f"({stats.basic_count} Basic, {stats.extended_count} Extended, "
        f"{stats.skipped_no_lcsc} without LCSC ID, {stats.unknown_lcsc} unknown on JLCPCB)."
    )
    return 0
