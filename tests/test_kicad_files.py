from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from partsmith.kicad_files import (
    LegacyFootprintError,
    SymbolLibrary,
    SymbolNotFoundError,
    footprint_pad_numbers,
)
from partsmith.symbol_model import Alternate, ElectricalType, Field, Pin, Point, Rectangle

FIXTURES = Path(__file__).parent / "fixtures" / "symbol_editor"
LIBRARY = FIXTURES / "fixture.kicad_sym"
SWITCH = "SW_Push_TS-1187A-B-A-B"

requires_kicad_cli = pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="needs kicad-cli")


@pytest.fixture
def library(tmp_path: Path) -> SymbolLibrary:
    path = tmp_path / "library.kicad_sym"
    shutil.copy(LIBRARY, path)
    return SymbolLibrary.load(path)


def reload(library: SymbolLibrary) -> SymbolLibrary:
    library.save()
    return SymbolLibrary.load(library.path)


def kicad_loads(path: Path, tmp_path: Path) -> bool:
    result = subprocess.run(
        ["kicad-cli", "sym", "export", "svg", "-o", str(tmp_path / "svg"), str(path)],
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def test_unedited_library_saves_byte_identical(library: SymbolLibrary) -> None:
    library.save()
    assert library.path.read_text() == LIBRARY.read_text()


def test_lists_symbols_and_fields(library: SymbolLibrary) -> None:
    assert library.names() == ["NTC_0603_10k", SWITCH, "SW_Push_Child"]
    fields = {field.name: field for field in library.fields("NTC_0603_10k")}
    assert fields["Value"] == Field("Value", "10k", hidden=False)
    assert fields["LCSC ID"].hidden
    assert fields["Note"].value == "Private field fixture"


def test_reads_stacked_hidden_pins(library: SymbolLibrary) -> None:
    pins = {pin.number: pin for pin in library.pins(SWITCH)}
    assert sorted(pins) == ["1", "2", "3", "4"]
    assert pins["1"].position == pins["2"].position
    assert pins["2"].hidden and not pins["1"].hidden
    assert pins["1"].electrical_type is ElectricalType.PASSIVE


def test_missing_symbol_raises(library: SymbolLibrary) -> None:
    with pytest.raises(SymbolNotFoundError):
        library.pins("NOPE")


def test_set_field_updates_and_adds(library: SymbolLibrary) -> None:
    library.set_field(SWITCH, Field("Value", "SW_Changed", hidden=False))
    library.set_field(SWITCH, Field("New Field", "x"))
    fields = {field.name: field for field in reload(library).fields(SWITCH)}
    assert fields["Value"] == Field("Value", "SW_Changed", hidden=False)
    assert fields["New Field"] == Field("New Field", "x", hidden=True)


def test_new_field_goes_before_the_kicad_fields(library: SymbolLibrary) -> None:
    library.set_field(SWITCH, Field("New Field", "x"))
    names = [field.name for field in reload(library).fields(SWITCH)]
    assert names.index("New Field") < names.index("ki_keywords")


def test_remove_field(library: SymbolLibrary) -> None:
    library.remove_field("NTC_0603_10k", "Note")
    assert "Note" not in {field.name for field in reload(library).fields("NTC_0603_10k")}


def test_copy_flattens_extends(library: SymbolLibrary) -> None:
    library.copy_symbol(library, "SW_Push_Child", "SW_Flat")
    copied = reload(library)
    fields = {field.name: field.value for field in copied.fields("SW_Flat")}
    parent = {field.name: field.value for field in copied.fields(SWITCH)}
    child = {field.name: field.value for field in copied.fields("SW_Push_Child")}
    assert fields["Value"] == "SW_Flat"
    assert fields["Description"] == child["Description"] == "Child override"
    assert fields["LCSC ID"] == parent["LCSC ID"]
    assert [pin.number for pin in copied.pins("SW_Flat")] == [
        pin.number for pin in copied.pins(SWITCH)
    ]


def test_copy_refuses_existing_name(library: SymbolLibrary) -> None:
    with pytest.raises(ValueError, match="already exists"):
        library.copy_symbol(library, SWITCH, "NTC_0603_10k")


def test_replace_pins_round_trips(library: SymbolLibrary) -> None:
    pins = [
        Pin("1", "IN", ElectricalType.INPUT, Point(-7.62, 2.54), 0, 2.54, unit=1),
        Pin(
            "2",
            "GPIO0",
            ElectricalType.BIDIRECTIONAL,
            Point(7.62, 0),
            180,
            2.54,
            unit=1,
            alternates=(Alternate("UART0_TX", ElectricalType.OUTPUT),),
        ),
        Pin("3", "GND", ElectricalType.POWER_IN, Point(0, -5.08), 90, 2.54, unit=1),
        Pin("4", "EP", ElectricalType.PASSIVE, Point(0, -5.08), 90, 2.54, hidden=True, unit=1),
    ]
    library.replace_pins(SWITCH, pins)
    assert reload(library).pins(SWITCH) == pins


def test_body_and_graphics_round_trip(library: SymbolLibrary) -> None:
    body = Rectangle.centered(10.16, 7.62)
    library.set_body("NTC_0603_10k", body)
    library.add_circle("NTC_0603_10k", Point(-1.27, 1.27), 0.25, filled=True)
    library.add_text("NTC_0603_10k", "NTC", Point(0, 0))
    assert reload(library).body("NTC_0603_10k") == body


@requires_kicad_cli
def test_edited_library_loads_in_kicad(library: SymbolLibrary, tmp_path: Path) -> None:
    library.copy_symbol(library, "SW_Push_Child", "SW_Flat")
    library.set_field("SW_Flat", Field("LCSC ID", "C1"))
    library.add_circle("SW_Flat", Point(0, 0), 0.5, filled=True)
    library.add_text("SW_Flat", "TEXT", Point(0, 2.54))
    library.save()
    assert kicad_loads(library.path, tmp_path)


def test_footprint_pad_numbers() -> None:
    assert footprint_pad_numbers(FIXTURES / "switch.kicad_mod") == {"1", "2", "3", "4"}


def test_legacy_footprint_raises() -> None:
    with pytest.raises(LegacyFootprintError, match="fp upgrade"):
        footprint_pad_numbers(FIXTURES / "legacy_switch.kicad_mod")


def test_legacy_hidden_field_is_reported_not_swallowed(tmp_path: Path) -> None:
    path = tmp_path / "legacy.kicad_sym"
    text = LIBRARY.read_text()
    legacy = text.replace(
        "\t\t\t(hide yes)\n\t\t\t(effects\n\t\t\t\t(font\n\t\t\t\t\t(size 1.27 1.27)\n\t\t\t\t)\n\t\t\t)",
        "\t\t\t(effects\n\t\t\t\t(font\n\t\t\t\t\t(size 1.27 1.27)\n\t\t\t\t)\n\t\t\t\t(hide yes)\n\t\t\t)",
        1,
    )
    assert legacy != text
    path.write_text(legacy)
    library = SymbolLibrary.load(path)
    assert any("hide" in warning for warning in library.warnings)
    library.save()
    assert path.read_text() == legacy


def test_canonical_library_has_no_warnings(library: SymbolLibrary) -> None:
    assert library.warnings == []
