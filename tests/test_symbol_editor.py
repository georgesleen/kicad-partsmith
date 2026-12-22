from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from partsmith.config import LibraryConfig
from partsmith.kicad_files import SymbolLibrary
from partsmith.symbol_editor import (
    apply_spec,
    check_symbol,
    describe_symbol,
    geometry_problems,
    main,
    pin_pad_problems,
)
from partsmith.symbol_model import ElectricalType, Pin, Point, Rectangle
from partsmith.symbol_spec import SpecError, load_spec

FIXTURES = Path(__file__).parent / "fixtures" / "symbol_editor"
SWITCH = "SW_Push_TS-1187A-B-A-B"
SWITCH_FOOTPRINT = "SW-SMD_4P-L5.1-W5.1-P3.70-LS6.5-TL_H1.5"
SPEC = f"""
symbol = "GS_Test:SW_Built"
template = "GS_Test:{SWITCH}"

[fields]
Value = "SW_Built"
"LCSC ID" = "C318884"

[pins.type]
"#1" = "passive"

[layout]
width = 5.08
height = 5.08
left = [["1", "2"]]
right = [["3", "4"]]

[[graphics.circle]]
center = [0, 0]
radius = 0.3
"""


@pytest.fixture
def library_repo(repo: LibraryConfig) -> LibraryConfig:
    shutil.copy(FIXTURES / "fixture.kicad_sym", repo.symbol_path / "GS_Test.kicad_sym")
    pretty = repo.footprint_path / "GS_Switches.pretty"
    pretty.mkdir()
    shutil.copy(FIXTURES / "switch.kicad_mod", pretty / f"{SWITCH_FOOTPRINT}.kicad_mod")
    return repo


def write_spec(tmp_path: Path, text: str = SPEC) -> Path:
    path = tmp_path / "spec.toml"
    path.write_text(text)
    return path


def test_apply_builds_symbol_from_template(library_repo: LibraryConfig, tmp_path: Path) -> None:
    library = apply_spec(load_spec(write_spec(tmp_path)), replace_existing=False)
    reloaded = SymbolLibrary.load(library.path)
    fields = {field.name: field.value for field in reloaded.fields("SW_Built")}
    assert fields["Value"] == "SW_Built"
    assert fields["LCSC ID"] == "C318884"
    pins = {pin.number: pin for pin in reloaded.pins("SW_Built")}
    assert pins["1"].position == pins["2"].position == Point(-5.08, 0)
    assert pins["2"].hidden and not pins["1"].hidden
    assert reloaded.body("SW_Built") == Rectangle.centered(5.08, 5.08)
    titles = [
        field for field in reloaded.fields("SW_Built") if field.name in ("Reference", "Value")
    ]
    assert len(titles) == 2
    assert check_symbol(reloaded, "SW_Built") == []


def test_apply_refuses_to_overwrite_without_replace(
    library_repo: LibraryConfig, tmp_path: Path
) -> None:
    spec = load_spec(write_spec(tmp_path))
    apply_spec(spec, replace_existing=False)
    with pytest.raises(SpecError, match="--replace"):
        apply_spec(spec, replace_existing=False)
    first = (library_repo.symbol_path / "GS_Test.kicad_sym").read_text()
    apply_spec(spec, replace_existing=True)
    assert (library_repo.symbol_path / "GS_Test.kicad_sym").read_text() == first


def test_apply_without_template_needs_existing_symbol(
    library_repo: LibraryConfig, tmp_path: Path
) -> None:
    spec = load_spec(write_spec(tmp_path, 'symbol = "GS_Test:Missing"\n'))
    with pytest.raises(SpecError, match="names no template"):
        apply_spec(spec, replace_existing=False)


def test_check_reports_pad_and_grid_problems() -> None:
    pins = [
        Pin("1", "A", ElectricalType.INPUT, Point(-1.27, 0)),
        Pin("2", "B", ElectricalType.INPUT, Point(2.54, 0)),
        Pin("3", "C", ElectricalType.INPUT, Point(2.54, 0)),
    ]
    assert pin_pad_problems(pins, {"1", "2", "4"}) == ["pin 3 has no pad", "pad 4 has no pin"]
    problems = geometry_problems(pins, Rectangle(Point(-1, 2), Point(3, -2)))
    assert any("pin 1 (A)" in problem and "off the 2.54 mm grid" in problem for problem in problems)
    assert any("overlap at (2.54, 0)" in problem for problem in problems)
    assert any("not the origin" in problem for problem in problems)


def test_check_flags_legacy_footprint(library_repo: LibraryConfig) -> None:
    pretty = library_repo.footprint_path / "GS_Switches.pretty"
    shutil.copy(FIXTURES / "legacy_switch.kicad_mod", pretty / f"{SWITCH_FOOTPRINT}.kicad_mod")
    library = SymbolLibrary.load(library_repo.symbol_path / "GS_Test.kicad_sym")
    assert any("fp upgrade" in problem for problem in check_symbol(library, SWITCH))


def test_describe_lists_fields_and_pins(library_repo: LibraryConfig) -> None:
    library = SymbolLibrary.load(library_repo.symbol_path / "GS_Test.kicad_sym")
    text = describe_symbol(library, SWITCH)
    assert "LCSC ID = 'C318884'" in text
    assert "hidden" in text


@pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="needs kicad-cli")
def test_cli_apply_and_show(
    library_repo: LibraryConfig, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["apply", str(write_spec(tmp_path))]) == 0
    assert main(["show", "GS_Test:SW_Built"]) == 0
    out = capsys.readouterr().out
    assert "check passed" in out and "SW_Built (GS_Test.kicad_sym)" in out


def test_cli_reports_errors(
    library_repo: LibraryConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["show", "GS_Nope:X"]) == 1
    assert "no symbol library 'GS_Nope'" in capsys.readouterr().err
