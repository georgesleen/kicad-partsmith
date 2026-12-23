from __future__ import annotations

from pathlib import Path

import pytest

from partsmith.config import LibraryConfig
from partsmith.lcsc_api import LCSCPart
from partsmith.passive_creator import (
    build_derived_symbol_block,
    build_description,
    build_symbol_name,
    determine_library_name,
    find_base_symbol,
    normalize_capacitance,
    normalize_resistance,
    normalize_value,
    run_passive_creator,
    update_base_symbol_block,
)
from partsmith.symbols import SymbolBlock, parse_symbol_properties, parse_top_level_symbols

# ---------------------------------------------------------------------------
# Value normalisation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("5.1kΩ", "5.1k"),
        ("100Ω", "100R"),
        ("4.7MΩ", "4.7M"),
        ("10kΩ", "10k"),
        ("0Ω", "0R"),
        ("1.5k", "1.5k"),
        (" 47k ", "47k"),
    ],
)
def test_normalize_resistance(raw: str, expected: str) -> None:
    assert normalize_resistance(raw) == expected


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("100nF", "100nF"),
        ("10µF", "10uF"),
        ("22pF", "22pF"),
        (" 4.7µF ", "4.7uF"),
    ],
)
def test_normalize_capacitance(raw: str, expected: str) -> None:
    assert normalize_capacitance(raw) == expected


def test_normalize_value_dispatches_by_category() -> None:
    assert normalize_value("10kΩ", "Resistors") == "10k"
    assert normalize_value("100nF", "Capacitors") == "100nF"
    assert normalize_value("some value", "Other") == "some value"


# ---------------------------------------------------------------------------
# Symbol & library naming
# ---------------------------------------------------------------------------


def test_build_symbol_name() -> None:
    assert build_symbol_name("Resistors", "0603", "10k") == "R_0603_10k"
    assert build_symbol_name("Capacitors", "0805", "100nF") == "C_0805_100nF"


def test_determine_library_name() -> None:
    assert determine_library_name("Resistors", "0603") == "GS_Resistor_0603"
    assert determine_library_name("Capacitors", "0402") == "GS_Capacitor_0402"


def test_determine_library_name_rejects_unknown_category() -> None:
    from partsmith.errors import ImportErrorWithExitCode

    with pytest.raises(ImportErrorWithExitCode):
        determine_library_name("Inductors", "0603")


# ---------------------------------------------------------------------------
# Description builders
# ---------------------------------------------------------------------------


def _make_part(**kwargs) -> LCSCPart:
    defaults = dict(
        lcsc_id="C1",
        manufacturer="Test",
        mpn="TEST-1",
        description="test",
        datasheet_url="",
        package="0603",
        category="",
        parent_category="Resistors",
        attributes={},
    )
    defaults.update(kwargs)
    return LCSCPart(**defaults)


def test_build_resistor_description() -> None:
    part = _make_part(
        parent_category="Resistors",
        attributes={
            "Tolerance": "±1%",
            "Power": "100mW",
            "Voltage Rating": "75V",
            "Temperature Coefficient": "±100ppm/℃",
        },
    )
    desc = build_description(part, "10k")
    assert desc == "10k 1% Resistor, 100mW Max Power, 75V Max Voltage, 100ppm"


def test_build_capacitor_description() -> None:
    part = _make_part(
        parent_category="Capacitors",
        attributes={
            "Tolerance": "±10%",
            "Voltage Rating": "50V",
            "Temperature Coefficient": "X7R",
        },
    )
    desc = build_description(part, "100nF")
    assert desc == "100nF 10% Unpolarized Capacitor, 50V Max Voltage, X7R"


# ---------------------------------------------------------------------------
# find_base_symbol
# ---------------------------------------------------------------------------


def test_find_base_symbol(tmp_path: Path) -> None:
    lib = tmp_path / "GS_Test.kicad_sym"
    lib.write_text(
        "(kicad_symbol_lib\n"
        "\t(version 20241209)\n"
        '\t(generator "kicad_symbol_editor")\n'
        '\t(generator_version "9.0")\n'
        '\t(symbol "R_Base"\n'
        "\t\t(pin_numbers (hide yes))\n"
        "\t\t(pin_names (offset 0))\n"
        "\t\t(exclude_from_sim no)\n"
        "\t\t(in_bom yes)\n"
        "\t\t(on_board yes)\n"
        '\t\t(property "Reference" "R"\n'
        "\t\t\t(at 0 0 0)\n"
        "\t\t\t(effects (font (size 1.27 1.27)))\n"
        "\t\t)\n"
        '\t\t(property "Value" "Base"\n'
        "\t\t\t(at 0 0 0)\n"
        "\t\t\t(effects (font (size 1.27 1.27)))\n"
        "\t\t)\n"
        '\t\t(symbol "R_Base_0_1"\n'
        "\t\t\t(polyline (pts (xy 0 1) (xy 0 -1)) (stroke (width 0) (type default)) (fill (type none)))\n"
        "\t\t)\n"
        '\t\t(symbol "R_Base_1_1"\n'
        '\t\t\t(pin passive line (at 0 2 270) (length 1) (name "~" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))\n'
        "\t\t)\n"
        "\t\t(embedded_fonts no)\n"
        "\t)\n"
        '\t(symbol "R_Derived"\n'
        '\t\t(extends "R_Base")\n'
        '\t\t(property "Reference" "R"\n'
        "\t\t\t(at 0 0 0)\n"
        "\t\t\t(effects (font (size 1.27 1.27)))\n"
        "\t\t)\n"
        '\t\t(property "Value" "Derived"\n'
        "\t\t\t(at 0 0 0)\n"
        "\t\t\t(effects (font (size 1.27 1.27)))\n"
        "\t\t)\n"
        "\t\t(embedded_fonts no)\n"
        "\t)\n"
        ")\n",
        encoding="utf-8",
    )

    base = find_base_symbol(lib)
    assert base.name == "R_Base"


# ---------------------------------------------------------------------------
# build_derived_symbol_block
# ---------------------------------------------------------------------------


def test_build_derived_symbol_block() -> None:
    base_text = (
        '\t(symbol "R_0603_5.1k"\n'
        "\t\t(pin_numbers (hide yes))\n"
        "\t\t(pin_names (offset 0))\n"
        "\t\t(exclude_from_sim no)\n"
        "\t\t(in_bom yes)\n"
        "\t\t(on_board yes)\n"
        '\t\t(property "Reference" "R"\n'
        "\t\t\t(at 2.54 0 90)\n"
        "\t\t\t(effects (font (size 1.27 1.27)))\n"
        "\t\t)\n"
        '\t\t(property "Value" "5.1k"\n'
        "\t\t\t(at -2.54 0 90)\n"
        "\t\t\t(effects (font (size 1.27 1.27)))\n"
        "\t\t)\n"
        '\t\t(property "Manufacturer" "UNI-ROYAL"\n'
        "\t\t\t(at 0 0 0)\n"
        "\t\t\t(effects (font (size 1.27 1.27)) (hide yes))\n"
        "\t\t)\n"
        '\t\t(property "LCSC ID" "C23186"\n'
        "\t\t\t(at 0 0 0)\n"
        "\t\t\t(effects (font (size 1.27 1.27)) (hide yes))\n"
        "\t\t)\n"
        '\t\t(symbol "R_0603_5.1k_0_1"\n'
        "\t\t\t(polyline (pts (xy 0 1) (xy 0 -1)) (stroke (width 0) (type default)) (fill (type none)))\n"
        "\t\t)\n"
        "\t\t(embedded_fonts no)\n"
        "\t)\n"
    )
    base = SymbolBlock(name="R_0603_5.1k", start=0, end=0, text=base_text)

    result = build_derived_symbol_block(
        base_symbol=base,
        new_name="R_0603_10k",
        overrides={
            "Value": "10k",
            "Manufacturer": "YAGEO",
            "LCSC ID": "C99999",
        },
    )

    assert '(symbol "R_0603_10k"' in result
    assert '(extends "R_0603_5.1k")' in result
    assert '"Value" "10k"' in result
    assert '"Manufacturer" "YAGEO"' in result
    assert '"LCSC ID" "C99999"' in result
    # Position preserved from base
    assert "(at 2.54 0 90)" in result  # Reference position
    assert "(at -2.54 0 90)" in result  # Value position
    assert "(embedded_fonts no)" in result
    # No graphical sub-symbols
    assert "R_0603_10k_0_1" not in result


# ---------------------------------------------------------------------------
# CLI entry point — LCSC ID validation
# ---------------------------------------------------------------------------


def test_run_passive_creator_rejects_invalid_lcsc_id(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = run_passive_creator(["--non-interactive", "NOTANID"])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "Error:" in captured.err


def test_run_passive_creator_rejects_numeric_lcsc_id(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = run_passive_creator(["--non-interactive", "12345"])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "Error:" in captured.err


def test_update_base_symbol_block_preserves_graphics_without_self_extends() -> None:
    base_text = (
        '\t(symbol "R_0402_1k"\n'
        '\t\t(property "Reference" "R"\n'
        "\t\t\t(at 0 0 0)\n"
        "\t\t)\n"
        '\t\t(property "LCSC ID" "C2906899"\n'
        "\t\t\t(at 0 0 0)\n"
        "\t\t)\n"
        '\t\t(symbol "R_0402_1k_0_1"\n'
        "\t\t\t(polyline (pts (xy 0 1) (xy 0 -1)))\n"
        "\t\t)\n"
        "\t)\n"
    )
    base = SymbolBlock(name="R_0402_1k", start=0, end=0, text=base_text)
    updated = update_base_symbol_block(base, {"LCSC ID": "C11702"})
    assert "(extends " not in updated
    assert '"LCSC ID" "C11702"' in updated
    assert '(symbol "R_0402_1k_0_1"' in updated


def test_basic_only_rejects_extended_and_out_of_stock(
    monkeypatch: pytest.MonkeyPatch,
    repo: object,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from partsmith.config import LibraryConfig

    assert isinstance(repo, LibraryConfig)
    lib_path = repo.repo_root / "symbols" / "GS_Resistor_0603.kicad_sym"
    lib_path.write_text(
        "(kicad_symbol_lib (version 20241209) (generator test)\n"
        '\t(symbol "R_0603_5.1k"\n'
        '\t\t(property "Reference" "R" (at 0 0 0))\n'
        '\t\t(property "Value" "5.1k" (at 0 0 0))\n'
        '\t\t(property "Datasheet" "~" (at 0 0 0))\n'
        '\t\t(property "Description" "5.1k" (at 0 0 0))\n'
        '\t\t(property "Manufacturer" "UNI-ROYAL" (at 0 0 0))\n'
        '\t\t(property "MPN" "0603WAF5101T5E" (at 0 0 0))\n'
        '\t\t(property "LCSC ID" "C23186" (at 0 0 0))\n'
        '\t\t(property "Package" "0603" (at 0 0 0))\n'
        "\t)\n"
        ")\n",
        encoding="utf-8",
    )

    extended_part = _make_part(
        lcsc_id="C23263",
        package="0603",
        attributes={"Resistance": "910kΩ"},
        stock=50000,
        jlcpcb_part_type="Extended",
    )
    monkeypatch.setattr("partsmith.passive_creator.fetch_part", lambda _cid: extended_part)
    rc = run_passive_creator(["--non-interactive", "--basic-only", "C23263"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "Extended ($3 feeder fee)" in captured.out
    assert "rejected by --basic-only" in captured.err

    oos_basic = _make_part(
        lcsc_id="C23196",
        package="0603",
        attributes={"Resistance": "51kΩ"},
        stock=0,
        jlcpcb_part_type="Basic",
    )
    monkeypatch.setattr("partsmith.passive_creator.fetch_part", lambda _cid: oos_basic)
    rc = run_passive_creator(["--non-interactive", "--basic-only", "C23196"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "OUT OF STOCK" in captured.out
    assert "rejected by --basic-only" in captured.err


# ---------------------------------------------------------------------------
# First symbol of a new package
# ---------------------------------------------------------------------------

SIBLING_LIBRARY = """(kicad_symbol_lib
	(version 20251024)
	(generator "kicad_symbol_editor")
	(generator_version "10.0")
	(symbol "R_2512_4.7R"
		(property "Reference" "R"
			(at 0 0 0)
		)
		(property "Value" "4.7R"
			(at 0 0 0)
		)
		(property "Footprint" "GS_Resistors:R_2512_6332Metric"
			(at 0 0 0)
		)
		(property "Datasheet" "https://example.com/old.pdf"
			(at 0 0 0)
		)
		(property "Description" "4.7R"
			(at 0 0 0)
		)
		(property "ki_fp_filters" "R_2512_*"
			(at 0 0 0)
		)
		(symbol "R_2512_4.7R_0_1"
			(polyline (pts (xy 0 1) (xy 0 -1)))
		)
	)
	(symbol "R_2512_1mR"
		(extends "R_2512_4.7R")
		(property "Reference" "R"
			(at 0 0 0)
		)
	)
)
"""


@pytest.fixture
def new_package(
    repo: LibraryConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> LibraryConfig:
    """A repo with 2512 resistors only, KiCad's 1206 footprint, and a 1206 resistor on LCSC."""
    (repo.symbol_path / "GS_Resistor_2512.kicad_sym").write_text(SIBLING_LIBRARY, "utf-8")
    (repo.footprint_path / "GS_Resistors.pretty").mkdir()
    stock = tmp_path / "stock" / "Resistor_SMD.pretty"
    stock.mkdir(parents=True)
    (stock / "R_1206_3216Metric.kicad_mod").write_text("(footprint stock)", "utf-8")
    monkeypatch.setenv("KICAD10_FOOTPRINT_DIR", str(stock.parent))
    monkeypatch.setattr("partsmith.passive_creator.fix_footprint_file", lambda _path, _style: [])
    part = _make_part(lcsc_id="C17928", package="1206", attributes={"Resistance": "1Ω"})
    monkeypatch.setattr("partsmith.passive_creator.fetch_part", lambda _cid: part)
    return repo


def test_new_package_starts_from_another_package(new_package: LibraryConfig) -> None:
    assert run_passive_creator(["--non-interactive", "C17928"]) == 0

    text = (new_package.symbol_path / "GS_Resistor_1206.kicad_sym").read_text("utf-8")
    (symbol,) = parse_top_level_symbols(text)
    values = {prop.name: prop.value for prop in parse_symbol_properties(symbol.text)}
    assert symbol.name == "R_1206_1R"
    assert values["Value"] == "1R"
    assert values["Footprint"] == "GS_Resistors:R_1206_3216Metric"
    assert values["ki_fp_filters"] == "R_1206_*"
    assert '(symbol "R_1206_1R_0_1"' in text
    assert "2512" not in text
    assert "(version 20251024)" in text
    footprint = new_package.footprint_path / "GS_Resistors.pretty/R_1206_3216Metric.kicad_mod"
    assert footprint.read_text("utf-8") == "(footprint stock)"


def test_new_package_keeps_an_existing_footprint(new_package: LibraryConfig) -> None:
    footprint = new_package.footprint_path / "GS_Resistors.pretty/R_1206_3216Metric.kicad_mod"
    footprint.write_text("(footprint mine)", "utf-8")
    assert run_passive_creator(["--non-interactive", "C17928"]) == 0
    assert footprint.read_text("utf-8") == "(footprint mine)"


def test_new_package_without_a_footprint_changes_nothing(
    new_package: LibraryConfig, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "stock/Resistor_SMD.pretty/R_1206_3216Metric.kicad_mod").unlink()
    assert run_passive_creator(["--non-interactive", "C17928"]) == 1
    assert "no R_1206 footprint" in capsys.readouterr().err
    assert not (new_package.symbol_path / "GS_Resistor_1206.kicad_sym").exists()


def test_new_package_needs_another_package_of_the_part_type(
    new_package: LibraryConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    (new_package.symbol_path / "GS_Resistor_2512.kicad_sym").unlink()
    assert run_passive_creator(["--non-interactive", "C17928"]) == 1
    assert "does not exist" in capsys.readouterr().err
