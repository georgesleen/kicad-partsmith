from __future__ import annotations

import base64
from pathlib import Path

from partsmith.preview import (
    footprint_preview_lines,
    kitty_delete_sequence,
    kitty_display_sequence,
    kitty_graphics_supported,
    render_footprint_png,
    render_symbol_png,
    symbol_preview_lines,
)
from tests.test_stock import STOCK_CONNECTOR_LIB, STOCK_DERIVED_LIB


def test_symbol_preview_lines_includes_description_footprint_and_pins(tmp_path: Path) -> None:
    lib = tmp_path / "Connector.kicad_sym"
    lib.write_text(STOCK_CONNECTOR_LIB, encoding="utf-8")

    lines = symbol_preview_lines(lib, "USB_C_Receptacle_USB2.0_16P")
    assert lines[0] == "USB 2.0-only 16P Type-C Receptacle connector"
    assert "Ref: J  Footprint: Connector_USB:USB_C_Receptacle_GCT_USB4085" in lines
    assert "Pins (1):" in lines
    assert "  A4: VBUS (passive)" in lines


def test_symbol_preview_lines_resolves_extends(tmp_path: Path) -> None:
    lib = tmp_path / "Regulator_Linear.kicad_sym"
    lib.write_text(STOCK_DERIVED_LIB, encoding="utf-8")

    lines = symbol_preview_lines(lib, "LDO_3V3")
    assert "3.3V Fixed LDO" in lines
    assert "Pins (1):" in lines
    assert "  1: IN (power_in)" in lines


def test_footprint_preview_lines_summarizes_pads_span_and_model(tmp_path: Path) -> None:
    fp = tmp_path / "XT60.kicad_mod"
    fp.write_text(
        '(footprint "XT60"\n'
        '\t(descr "Horizontal XT60 connector")\n'
        '\t(tags "power xt60")\n'
        "\t(attr through_hole)\n"
        '\t(pad "1" thru_hole circle (at -3.6 0) (size 5.8 5.8))\n'
        '\t(pad "2" thru_hole circle (at 3.6 0) (size 5.8 5.8))\n'
        '\t(pad "3" smd rect (at 0 4.0) (size 1 1))\n'
        '\t(model "${KICAD10_3DMODEL_DIR}/Connector.3dshapes/XT60.stpZ")\n'
        ")\n",
        encoding="utf-8",
    )

    lines = footprint_preview_lines(fp)
    assert "Horizontal XT60 connector" in lines
    assert "Tags: power xt60" in lines
    assert "Pads: 1 smd, 2 thru_hole" in lines
    assert "Type: through_hole" in lines
    assert "Span: 7.20 x 4.00 mm" in lines
    assert "3D: XT60.stpZ" in lines


def test_kitty_display_sequence_chunks_large_payload() -> None:
    payload = b"x" * 5000
    seq = kitty_display_sequence(payload, image_id=4242, cols=50, rows=12)
    assert seq.startswith("\x1b_Ga=T,f=100,t=d,i=4242,c=50,r=12,C=1,q=2,m=1;")
    assert "\x1b_Gm=0;" in seq
    encoded = base64.b64encode(payload).decode("ascii")
    assert encoded[:100] in seq
    assert kitty_delete_sequence(4242) == "\x1b_Ga=d,d=I,i=4242,q=2\x1b\\"


def test_kitty_graphics_supported_checks_env() -> None:
    assert not kitty_graphics_supported(env={"TERM": "xterm-256color"})


def test_render_png_returns_cached_file_without_running_subprocesses(tmp_path: Path) -> None:
    from partsmith.preview import _cache_key

    lib = tmp_path / "Connector.kicad_sym"
    cache = tmp_path / "cache"
    cache.mkdir()
    sym_png = cache / f"{_cache_key('sym', lib, 'USB_C')}.png"
    sym_png.write_bytes(b"png")
    assert render_symbol_png(lib, "USB_C", cache) == sym_png

    fp_dir = tmp_path / "Connector.pretty"
    fp_png = cache / f"{_cache_key('fp', fp_dir, 'USB_C_FP')}.png"
    fp_png.write_bytes(b"png")
    assert render_footprint_png(fp_dir, "USB_C_FP", cache) == fp_png
