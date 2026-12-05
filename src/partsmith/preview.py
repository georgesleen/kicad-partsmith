"""Instant text metadata and rendered Kitty image previews for symbols and footprints."""

from __future__ import annotations

import base64
import hashlib
import os
import re
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path

from .stock import extract_symbol_from_file
from .symbols import get_first_property_value, parse_symbol_properties

_PIN_START_RE = re.compile(r"^\(pin\s+(\S+)\s+\S+")
_PIN_NAME_RE = re.compile(r'\(name\s+"([^"]*)"')
_PIN_NUMBER_RE = re.compile(r'\(number\s+"([^"]*)"')
_FP_DESCR_RE = re.compile(r'\(descr\s+"([^"]*)"')
_FP_TAGS_RE = re.compile(r'\(tags\s+"([^"]*)"')
_FP_ATTR_RE = re.compile(r"\(attr\s+([^)]+)\)")
_FP_PAD_RE = re.compile(r'\(pad\s+"[^"]*"\s+(\S+)\s+\S+')
_FP_AT_RE = re.compile(r"\(at\s+(-?[\d.]+)\s+(-?[\d.]+)")
_FP_MODEL_RE = re.compile(r'\(model\s+"([^"]+)"')
_KITTY_CHUNK_SIZE = 4096


def symbol_preview_lines(lib_path: Path, symbol_name: str) -> list[str]:
    """Return compact metadata and pin lines for a symbol in ``lib_path``."""
    try:
        block = extract_symbol_from_file(lib_path, symbol_name, label="preview")
    except Exception:
        return []

    props = parse_symbol_properties(block.text)
    lines: list[str] = []
    if descr := get_first_property_value(props, "Description"):
        lines.append(descr)
    ref = get_first_property_value(props, "Reference")
    fp = get_first_property_value(props, "Footprint")
    if ref and fp:
        lines.append(f"Ref: {ref}  Footprint: {fp}")
    elif fp:
        lines.append(f"Footprint: {fp}")
    elif ref:
        lines.append(f"Ref: {ref}")

    pins = _parse_pins(block.text)
    if pins:
        lines.append(f"Pins ({len(pins)}):")
        for number, name, pin_type in pins:
            label = f"{number}: {name}" if name and name != "~" else number
            lines.append(f"  {label} ({pin_type})")
    return lines


def _parse_pins(symbol_text: str) -> list[tuple[str, str, str]]:
    """Return ``(number, name, electrical_type)`` for each pin in a symbol block."""
    pins: list[tuple[str, str, str]] = []
    raw_lines = symbol_text.splitlines()
    index = 0
    while index < len(raw_lines):
        stripped = raw_lines[index].strip()
        start_match = _PIN_START_RE.match(stripped)
        if not start_match:
            index += 1
            continue
        pin_type = start_match.group(1)
        depth = stripped.count("(") - stripped.count(")")
        chunk = [stripped]
        index += 1
        while index < len(raw_lines) and depth > 0:
            line = raw_lines[index]
            chunk.append(line)
            depth += line.count("(") - line.count(")")
            index += 1
        pin_text = "\n".join(chunk)
        name_match = _PIN_NAME_RE.search(pin_text)
        num_match = _PIN_NUMBER_RE.search(pin_text)
        pins.append(
            (
                num_match.group(1) if num_match else "?",
                name_match.group(1) if name_match else "",
                pin_type,
            )
        )
    return pins


def footprint_preview_lines(fp_path: Path) -> list[str]:
    """Return compact metadata, pad summary, size, and 3D model info for a ``.kicad_mod``."""
    try:
        text = fp_path.read_text(encoding="utf-8")
    except OSError:
        return []

    lines: list[str] = []
    if descr_match := _FP_DESCR_RE.search(text):
        if descr_match.group(1).strip():
            lines.append(descr_match.group(1).strip())
    if tags_match := _FP_TAGS_RE.search(text):
        if tags_match.group(1).strip():
            lines.append(f"Tags: {tags_match.group(1).strip()}")

    pad_counts: dict[str, int] = {}
    xs: list[float] = []
    ys: list[float] = []
    for line in text.splitlines():
        stripped = line.strip()
        if pad_match := _FP_PAD_RE.match(stripped):
            pad_type = pad_match.group(1)
            pad_counts[pad_type] = pad_counts.get(pad_type, 0) + 1
        if stripped.startswith("(at ") or "(at " in stripped:
            if at_match := _FP_AT_RE.search(stripped):
                xs.append(float(at_match.group(1)))
                ys.append(float(at_match.group(2)))

    if pad_counts:
        summary = ", ".join(f"{count} {kind}" for kind, count in sorted(pad_counts.items()))
        lines.append(f"Pads: {summary}")
    if attr_match := _FP_ATTR_RE.search(text):
        lines.append(f"Type: {attr_match.group(1).strip()}")
    if len(xs) >= 2 and len(ys) >= 2:
        width = max(xs) - min(xs)
        height = max(ys) - min(ys)
        if width > 0 or height > 0:
            lines.append(f"Span: {width:.2f} x {height:.2f} mm")

    models = _FP_MODEL_RE.findall(text)
    if models:
        names = ", ".join(Path(m).name for m in models)
        lines.append(f"3D: {names}")
    else:
        lines.append("3D: none")
    return lines


def kitty_graphics_supported(env: Mapping[str, str] | None = None) -> bool:
    """Return True when Kitty inline graphics and the SVG/PNG render tools are available."""
    environ = os.environ if env is None else env
    in_kitty = bool(environ.get("KITTY_WINDOW_ID")) or environ.get("TERM") == "xterm-kitty"
    if not in_kitty:
        return False
    return shutil.which("kicad-cli") is not None and shutil.which("magick") is not None


def _cache_key(prefix: str, path: Path, name: str) -> str:
    digest = hashlib.sha256(f"{prefix}:{path}:{name}".encode()).hexdigest()[:16]
    return f"{prefix}_{digest}"


def _svg_to_png(svg_path: Path, png_path: Path, *, background: str) -> Path | None:
    try:
        result = subprocess.run(
            [
                "magick",
                "-background",
                background,
                "-density",
                "400",
                str(svg_path),
                "-trim",
                "+repage",
                "-bordercolor",
                background,
                "-border",
                "16",
                "-resize",
                "720x480>",
                str(png_path),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return png_path if result.returncode == 0 and png_path.is_file() else None


def render_symbol_png(lib_path: Path, symbol_name: str, cache_dir: Path) -> Path | None:
    """Render a symbol from ``lib_path`` to a cached PNG via ``kicad-cli`` and ``magick``."""
    key = _cache_key("sym2", lib_path, symbol_name)
    png_path = cache_dir / f"{key}.png"
    if png_path.is_file():
        return png_path

    svg_dir = cache_dir / f"{key}_svg"
    svg_dir.mkdir(parents=True, exist_ok=True)
    try:
        result = subprocess.run(
            [
                "kicad-cli",
                "sym",
                "export",
                "svg",
                "--symbol",
                symbol_name,
                "-o",
                str(svg_dir),
                str(lib_path),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    svgs = sorted(svg_dir.glob("*.svg"))
    if not svgs:
        return None
    return _svg_to_png(svgs[0], png_path, background="white")


def render_footprint_png(fp_dir: Path, footprint_name: str, cache_dir: Path) -> Path | None:
    """Render a footprint from ``fp_dir`` to a cached PNG via ``kicad-cli`` and ``magick``."""
    key = _cache_key("fp2", fp_dir, footprint_name)
    png_path = cache_dir / f"{key}.png"
    if png_path.is_file():
        return png_path

    svg_dir = cache_dir / f"{key}_svg"
    svg_dir.mkdir(parents=True, exist_ok=True)
    try:
        result = subprocess.run(
            [
                "kicad-cli",
                "fp",
                "export",
                "svg",
                "--footprint",
                footprint_name,
                "-o",
                str(svg_dir),
                str(fp_dir),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    svgs = sorted(svg_dir.glob("*.svg"))
    if not svgs:
        return None
    return _svg_to_png(svgs[0], png_path, background="#1a1a1a")


def kitty_delete_sequence(image_id: int) -> str:
    """Return the Kitty Graphics Protocol escape sequence that deletes ``image_id``."""
    return f"\x1b_Ga=d,d=I,i={image_id},q=2\x1b\\"


def kitty_display_sequence(
    png_bytes: bytes,
    *,
    image_id: int,
    rows: int,
    cols: int | None = None,
) -> str:
    """Return the chunked Kitty Graphics Protocol escape sequence to display a PNG.

    Omitting ``cols`` lets Kitty preserve the image's native aspect ratio at ``rows`` height.
    """
    encoded = base64.b64encode(png_bytes).decode("ascii")
    chunks = [
        encoded[i : i + _KITTY_CHUNK_SIZE] for i in range(0, len(encoded), _KITTY_CHUNK_SIZE)
    ] or [""]
    size_part = f"c={cols},r={rows}" if cols is not None else f"r={rows}"
    parts: list[str] = []
    for index, chunk in enumerate(chunks):
        more = 1 if index < len(chunks) - 1 else 0
        if index == 0:
            header = f"a=T,f=100,t=d,i={image_id},{size_part},C=1,q=2,m={more}"
        else:
            header = f"m={more}"
        parts.append(f"\x1b_G{header};{chunk}\x1b\\")
    return "".join(parts)
