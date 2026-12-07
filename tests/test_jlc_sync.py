from __future__ import annotations

from pathlib import Path

from partsmith.jlc_sync import sync_library_files
from partsmith.symbols import (
    apply_jlcpcb_class,
    get_first_property_value,
    parse_symbol_properties,
    parse_top_level_symbols,
    tag_description_jlcpcb,
)
from partsmith.types import LcscId


def test_tag_description_jlcpcb_idempotent() -> None:
    assert tag_description_jlcpcb("10k 0603 resistor", "Basic") == "10k 0603 resistor, JLC Basic"
    assert (
        tag_description_jlcpcb("10k 0603 resistor, JLC Basic", "Basic")
        == "10k 0603 resistor, JLC Basic"
    )
    assert (
        tag_description_jlcpcb("10k 0603 resistor, JLC Extended", "Basic")
        == "10k 0603 resistor, JLC Basic"
    )
    assert tag_description_jlcpcb("", "Extended") == "JLC Extended"
    assert tag_description_jlcpcb("THT part", None) == "THT part"


def test_apply_jlcpcb_class_and_sync_library_files(tmp_path: Path) -> None:
    lib = tmp_path / "GS_Test.kicad_sym"
    lib.write_text(
        """(kicad_symbol_lib
\t(version 20241209)
\t(symbol "R_Basic"
\t\t(property "Reference" "R" (at 0 0 0) (effects (font (size 1.27 1.27))))
\t\t(property "Value" "10k" (at 0 0 0) (effects (font (size 1.27 1.27))))
\t\t(property "Description" "10k resistor" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
\t\t(property "LCSC ID" "C25804" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
\t\t(embedded_fonts no)
\t)
\t(symbol "IC_Extended"
\t\t(property "Reference" "U" (at 0 0 0) (effects (font (size 1.27 1.27))))
\t\t(property "Value" "LM74502" (at 0 0 0) (effects (font (size 1.27 1.27))))
\t\t(property "Description" "RPP controller" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
\t\t(property "LCSC ID" "C3236215" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
\t\t(embedded_fonts no)
\t)
\t(symbol "THT_Proto"
\t\t(property "Reference" "J" (at 0 0 0) (effects (font (size 1.27 1.27))))
\t\t(property "Value" "Header" (at 0 0 0) (effects (font (size 1.27 1.27))))
\t\t(property "Description" "Proto header" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))
\t\t(embedded_fonts no)
\t)
)
""",
        encoding="utf-8",
    )

    def fake_lookup(cid: LcscId) -> tuple[str | None, int | None]:
        return {
            "C25804": ("Basic", 100000),
            "C3236215": ("Extended", 500),
        }.get(str(cid), (None, None))

    stats = sync_library_files([lib], lookup=fake_lookup)
    assert stats.files_changed == 1
    assert stats.symbols_updated == 2
    assert stats.basic_count == 1
    assert stats.extended_count == 1
    assert stats.skipped_no_lcsc == 1

    symbols = {s.name: s for s in parse_top_level_symbols(lib.read_text(encoding="utf-8"))}
    p_basic = parse_symbol_properties(symbols["R_Basic"].text)
    assert get_first_property_value(p_basic, "JLCPCB Part Class") == "Basic"
    assert get_first_property_value(p_basic, "Description") == "10k resistor, JLC Basic"

    p_ext = parse_symbol_properties(symbols["IC_Extended"].text)
    assert get_first_property_value(p_ext, "JLCPCB Part Class") == "Extended"
    assert get_first_property_value(p_ext, "Description") == "RPP controller, JLC Extended"

    p_tht = parse_symbol_properties(symbols["THT_Proto"].text)
    assert get_first_property_value(p_tht, "JLCPCB Part Class") == ""
    assert get_first_property_value(p_tht, "Description") == "Proto header"

    # Re-running is a no-op
    stats2 = sync_library_files([lib], lookup=fake_lookup)
    assert stats2.files_changed == 0
    assert stats2.symbols_updated == 0
    assert apply_jlcpcb_class(symbols["R_Basic"].text, "Basic") == symbols["R_Basic"].text
