from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from partsmith.config import (
    ConfigError,
    FootprintStyle,
    LibraryConfig,
    _config_from_dict,
    reset_config,
    set_config,
)
from partsmith.footprint_model import Box, Marker, Pad, Pin1Marker, TextRole
from partsmith.footprint_style import (
    ARROW_LENGTH,
    SILK_TO_COPPER,
    body_outline,
    check_footprint,
    fab_reference_size,
    fix_footprint,
    footprint_files,
    main,
    marked_pad,
    marker_shape,
    pin_one_markers,
)
from partsmith.kicad_files import Footprint
from partsmith.symbol_model import Point

FIXTURES = Path(__file__).parent / "fixtures"
SWITCH = FIXTURES / "symbol_editor" / "switch.kicad_mod"
LEGACY_SWITCH = FIXTURES / "symbol_editor" / "legacy_switch.kicad_mod"
HEADER = FIXTURES / "footprint_style" / "header.kicad_mod"
STYLE = FootprintStyle(text_size=0.6, text_thickness=0.15, pin1_marker=Pin1Marker.ARROW)
requires_kicad_cli = pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="needs kicad-cli")


@pytest.fixture
def library(tmp_path: Path) -> Iterator[Path]:
    footprints = tmp_path / "footprints"
    (footprints / "GS_Switches.pretty").mkdir(parents=True)
    (footprints / "GS_Virtual.pretty").mkdir()
    shutil.copy(SWITCH, footprints / "GS_Switches.pretty" / "switch.kicad_mod")
    shutil.copy(HEADER, footprints / "GS_Virtual.pretty" / "logo.kicad_mod")
    set_config(LibraryConfig(repo_root=tmp_path, library_prefix="GS"))
    yield footprints
    reset_config()


def copy_of(source: Path, tmp_path: Path) -> Footprint:
    target = tmp_path / source.name
    shutil.copy(source, target)
    return Footprint.load(target)


def pad(number: str, x: float, y: float, width: float, height: float) -> Pad:
    return Pad(number, Box(x - width / 2, y - height / 2, x + width / 2, y + height / 2))


def test_style_rules_are_off_by_default(tmp_path: Path) -> None:
    style = _config_from_dict(tmp_path, {"library_prefix": "GS"}).footprint_style
    assert not style.any_rule
    assert check_footprint(Footprint.load(SWITCH), style) == []


def test_reads_the_footprint_table(tmp_path: Path) -> None:
    raw = {
        "library_prefix": "GS",
        "footprint": {
            "text_size": 0.6,
            "text_thickness": 0.15,
            "pin1_marker": "dot",
            "exclude": ["GS_Virtual.pretty/*"],
        },
    }
    style = _config_from_dict(tmp_path, raw).footprint_style
    assert style == FootprintStyle(0.6, 0.15, Pin1Marker.DOT, ("GS_Virtual.pretty/*",))


@pytest.mark.parametrize(
    ("table", "message"),
    [
        ({"pin1_marker": "circle"}, "pin1_marker must be one of"),
        ({"text_thickness": 0.15}, "text_thickness needs text_size"),
        ({"text_size": -1}, "text_size must be a positive number"),
        ({"text_size": True}, "text_size must be a positive number"),
        ({"exclude": "GS_Virtual.pretty/*"}, "exclude must be a list"),
        ({"pin_marker": "arrow"}, "unknown key"),
    ],
)
def test_rejects_a_bad_footprint_table(
    tmp_path: Path, table: dict[str, object], message: str
) -> None:
    with pytest.raises(ConfigError, match=message):
        _config_from_dict(tmp_path, {"library_prefix": "GS", "footprint": table})


@pytest.mark.parametrize(
    ("width", "height", "angle", "expected"),
    [
        (1.0, 0.5, 0, 0.25),
        (1.6, 0.8, 0, 0.4),
        (2.0, 1.25, 0, 0.5),
        (5.0, 4.0, 0, 0.6),
        (0.5, 1.0, 90, 0.25),
        (0.6, 0.3, 0, 0.15),
    ],
)
def test_fab_reference_shrinks_to_fit_small_bodies(
    width: float, height: float, angle: float, expected: float
) -> None:
    body = Box(-width / 2, -height / 2, width / 2, height / 2)
    assert fab_reference_size(body, angle, 0.6) == expected


def test_fab_reference_keeps_full_size_without_a_body() -> None:
    assert fab_reference_size(None, 0, 0.6) == 0.6


def test_arrow_matches_the_stock_soic_arrow() -> None:
    pads = [pad(str(n + 1), -2.475, -1.905 + 1.27 * n, 1.95, 0.6) for n in range(4)]
    pads += [pad(str(8 - n), 2.475, -1.905 + 1.27 * n, 1.95, 0.6) for n in range(4)]
    tip, left, right = marker_shape(pads, Pin1Marker.ARROW)
    # KiCad's SOIC-8_3.9x4.9mm_P1.27mm arrow has its tip at (-2.6, -2.47).
    assert abs(tip.x + 2.6) < 0.15
    assert abs(tip.y + 2.47) < 0.01
    assert left.y == right.y == pytest.approx(tip.y - ARROW_LENGTH)


def test_arrow_clears_all_copper() -> None:
    pads = [
        pad("1", -0.9375, -0.95, 1.475, 0.6),
        pad("2", -0.9375, 0.95, 1.475, 0.6),
        pad("3", 0.9375, 0, 1.475, 0.6),
    ]
    shape = marker_shape(pads, Pin1Marker.ARROW)
    arrow = Box.around(shape)
    assert not any(arrow.overlaps(item.box.inflated(SILK_TO_COPPER)) for item in pads)


def test_checks_text_sizes_and_the_pin_one_marker() -> None:
    problems = check_footprint(Footprint.load(SWITCH), STYLE)
    assert "Reference text is 1 x 1 mm, 0.15 mm thick, want 0.6 x 0.6 mm, 0.15 mm thick" in (
        problems
    )
    assert "pin-1 dot on the silkscreen, want an arrow" in problems
    assert "no pin-1 arrow" in problems


def test_fix_makes_the_footprint_pass(tmp_path: Path) -> None:
    footprint = copy_of(SWITCH, tmp_path)
    assert fix_footprint(footprint, STYLE)
    footprint.save()
    fixed = Footprint.load(footprint.path)
    assert check_footprint(fixed, STYLE) == []
    texts = {text.role: text for text in fixed.texts()}
    assert texts[TextRole.REFERENCE].size == (0.6, 0.6)
    (arrow,) = pin_one_markers(fixed)
    assert arrow.kind is Pin1Marker.ARROW and arrow.filled
    assert fix_footprint(fixed, STYLE) == []


def test_fix_draws_a_dot_when_the_style_wants_one(tmp_path: Path) -> None:
    footprint = copy_of(HEADER, tmp_path)
    style = FootprintStyle(pin1_marker=Pin1Marker.DOT)
    assert fix_footprint(footprint, style) == ["placed pin-1 dot (removed arrow)"]
    (dot,) = pin_one_markers(footprint)
    assert dot.kind is Pin1Marker.DOT


def test_a_hollow_triangle_at_pin_one_counts_as_an_arrow() -> None:
    footprint = Footprint.load(HEADER)
    (arrow,) = pin_one_markers(footprint)
    assert not arrow.filled and len(arrow.items) == 3
    assert check_footprint(footprint, STYLE) == []


def test_a_stray_fab_dot_is_not_the_body() -> None:
    assert body_outline(Footprint.load(HEADER)) == Box(-4.2, -1.5, 4.2, 1.5).inflated(0.025)


def test_directory_search_skips_excluded_footprints(library: Path) -> None:
    style = FootprintStyle(exclude=("GS_Virtual.pretty/*",))
    assert [path.name for path in footprint_files([], style)] == ["switch.kicad_mod"]
    logo = library / "GS_Virtual.pretty" / "logo.kicad_mod"
    assert footprint_files([logo], style) == [logo]


def test_check_reports_a_legacy_footprint(
    library: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    shutil.copy(LEGACY_SWITCH, library / "GS_Switches.pretty" / "legacy.kicad_mod")
    assert main(["check", str(library / "GS_Switches.pretty")]) == 1
    assert "legacy (module ...) format" in capsys.readouterr().out


@requires_kicad_cli
def test_fix_upgrades_and_fixes_a_legacy_footprint(library: Path) -> None:
    legacy = library / "GS_Switches.pretty" / "legacy.kicad_mod"
    shutil.copy(LEGACY_SWITCH, legacy)
    set_config(LibraryConfig(repo_root=library.parent, library_prefix="GS", footprint_style=STYLE))
    assert main(["fix", str(legacy)]) == 0
    assert check_footprint(Footprint.load(legacy), STYLE) == []
    assert main(["check", str(legacy)]) == 0


def test_a_corner_arrow_marks_the_pad_it_points_at() -> None:
    # KiCad's QFN-16 arrow sits at the body corner, nearer pad 16 than pad 1.
    pads = [pad("1", -1.4625, -0.75, 0.825, 0.25), pad("16", -0.75, -1.4625, 0.25, 0.825)]
    corners = (Point(-1.61, -1.61), Point(-1.85, -1.94), Point(-1.37, -1.94))
    arrow = Marker(Pin1Marker.ARROW, Box.around(list(corners)), True, frozenset(), corners)
    assert marked_pad(pads, arrow) == pads[0]


def test_fix_keeps_a_correct_arrow_and_drops_the_extra_dot(tmp_path: Path) -> None:
    footprint = copy_of(HEADER, tmp_path)
    footprint.add_dot(Point(-4.0, 1.0), 0.1, 0.12)
    assert fix_footprint(footprint, STYLE) == ["removed pin-1 dot"]
    (arrow,) = pin_one_markers(footprint)
    assert len(arrow.items) == 3


def test_a_custom_pad_box_covers_its_primitives() -> None:
    pads = {item.number: item for item in Footprint.load(HEADER).pads()}
    assert pads["3"].box == Box(2.04, -0.8, 3.04, 0.8)
