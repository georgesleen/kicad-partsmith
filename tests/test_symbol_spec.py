from __future__ import annotations

import math
from pathlib import Path

import pytest

from partsmith.symbol_model import Alternate, ElectricalType, Pin, Point, Side
from partsmith.symbol_spec import (
    Align,
    Layout,
    SpecError,
    SymbolReference,
    edit_pins,
    load_spec,
    parse_spec,
    place_pins,
    title_positions,
)

IO = ElectricalType.BIDIRECTIONAL
POWER = ElectricalType.POWER_IN


def pins(*names: str) -> list[Pin]:
    return [Pin(str(number), name, IO) for number, name in enumerate(names, start=1)]


def on_grid(value: float, pitch: float = 2.54) -> bool:
    return math.isclose(round(value / pitch) * pitch, value, abs_tol=1e-6)


def pin_root(pin: Pin) -> Point:
    """The end of the pin that touches the body."""
    radians = math.radians(pin.angle)
    return Point(
        round(pin.position.x + pin.length * math.cos(radians), 4),
        round(pin.position.y + pin.length * math.sin(radians), 4),
    )


def test_layout_puts_every_pin_end_on_grid_and_every_root_on_the_body() -> None:
    layout = Layout(
        width=10.16,
        sides={
            Side.LEFT: ["A", "", "B"],
            Side.RIGHT: ["C", "D"],
            Side.TOP: ["E", "F"],
            Side.BOTTOM: [["G", "H"]],
        },
    )
    placed, body = place_pins(pins(*"ABCDEFGH"), layout)
    left, right = body.start.x, body.end.x
    top, bottom = body.start.y, body.end.y
    for pin in placed:
        assert on_grid(pin.position.x) and on_grid(pin.position.y), pin
        root = pin_root(pin)
        on_vertical_edge = root.x in (left, right) and bottom <= root.y <= top
        on_horizontal_edge = root.y in (top, bottom) and left <= root.x <= right
        assert on_vertical_edge or on_horizontal_edge, pin
        assert (
            pin.side
            is {
                "A": Side.LEFT,
                "B": Side.LEFT,
                "C": Side.RIGHT,
                "D": Side.RIGHT,
                "E": Side.TOP,
                "F": Side.TOP,
                "G": Side.BOTTOM,
                "H": Side.BOTTOM,
            }[pin.name]
        )


def test_visible_pins_never_overlap_and_stacked_pins_hide() -> None:
    placed, _ = place_pins(
        pins("GND", "EP", "IN", "OUT"),
        Layout(
            width=10.16,
            sides={Side.LEFT: ["IN"], Side.RIGHT: ["OUT"], Side.BOTTOM: [["GND", "EP"]]},
        ),
    )
    visible = [pin.position for pin in placed if not pin.hidden]
    assert len(visible) == len(set(visible))
    by_name = {pin.name: pin for pin in placed}
    assert by_name["EP"].hidden and not by_name["GND"].hidden
    assert by_name["EP"].position == by_name["GND"].position


def test_sides_run_top_to_bottom_and_left_to_right_with_gaps() -> None:
    placed, _ = place_pins(
        pins("A", "B", "C", "D"),
        Layout(width=10.16, sides={Side.LEFT: ["A", "", "B"], Side.TOP: ["C", "D"]}),
    )
    by_name = {pin.name: pin.position for pin in placed}
    assert by_name["A"].y - by_name["B"].y == pytest.approx(2 * 2.54)
    assert by_name["C"].x < by_name["D"].x


def test_auto_height_leaves_one_pitch_above_the_first_pin() -> None:
    names = [f"GPIO{n}" for n in range(48)]
    right: list[str | list[str]] = []
    for n, name in enumerate(names):
        if n and n % 8 == 0:
            right.append("")
        right.append(name)
    placed, body = place_pins(pins(*names), Layout(width=50.8, sides={Side.RIGHT: right}))
    assert body.start.y == pytest.approx(68.58)
    assert max(pin.position.y for pin in placed) == pytest.approx(66.04)
    assert min(pin.position.y for pin in placed) == pytest.approx(-66.04)


def test_duplicate_names_are_taken_in_pin_number_order() -> None:
    placed, _ = place_pins(
        pins("IOVDD", "IOVDD", "IOVDD"),
        Layout(width=10.16, sides={Side.TOP: ["IOVDD", "IOVDD", "IOVDD"]}),
    )
    assert [pin.number for pin in sorted(placed, key=lambda pin: pin.position.x)] == ["1", "2", "3"]


def test_layout_errors_name_the_problem() -> None:
    with pytest.raises(SpecError, match=r"unplaced: B \(#2\)"):
        place_pins(pins("A", "B"), Layout(width=10.16, sides={Side.LEFT: ["A"]}))
    with pytest.raises(SpecError, match="no unplaced pin matches 'Z'"):
        place_pins(pins("A"), Layout(width=10.16, sides={Side.LEFT: ["A", "Z"]}))
    with pytest.raises(SpecError, match="width must be a multiple"):
        place_pins(pins("A"), Layout(width=7.62, sides={Side.LEFT: ["A"]}))


def test_edit_pins_by_name_and_number() -> None:
    spec = parse_spec(
        {
            "symbol": "GS_MCU:X",
            "pins": {
                "rename": {"#2": "GPIO40_ADC0"},
                "type": {"VDD": "power_in"},
                "alternates": {"GPIO0": ["UART0_TX:output", "SPI0_RX:input"]},
            },
        }
    )
    edited = edit_pins(pins("GPIO0", "GPIO40", "VDD", "VDD"), spec)
    assert [pin.name for pin in edited] == ["GPIO0", "GPIO40_ADC0", "VDD", "VDD"]
    assert [pin.electrical_type for pin in edited[2:]] == [POWER, POWER]
    assert edited[0].alternates == (
        Alternate("UART0_TX", ElectricalType.OUTPUT),
        Alternate("SPI0_RX", ElectricalType.INPUT),
    )
    with pytest.raises(SpecError, match="no pin matches 'NOPE'"):
        edit_pins(pins("A"), parse_spec({"symbol": "L:S", "pins": {"type": {"NOPE": "input"}}}))


def test_pin_table_replaces_template_pins() -> None:
    spec = parse_spec(
        {"symbol": "L:S", "pins": {"table": [["1", "VDD", "power_in"], [2, "IO", "bidirectional"]]}}
    )
    assert edit_pins(pins("OLD"), spec) == [Pin("1", "VDD", POWER), Pin("2", "IO", IO)]


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({}, "needs a symbol"),
        ({"symbol": "NoColon"}, "LIBRARY:SYMBOL"),
        ({"symbol": "L:S", "colour": 1}, "unknown spec keys: colour"),
        ({"symbol": "L:S", "pins": {"type": {"A": "power"}}}, "unknown electrical type 'power'"),
        ({"symbol": "L:S", "pins": {"alternates": {"A": ["TX"]}}}, "NAME:type"),
        (
            {"symbol": "L:S", "pins": {"table": [["1", "A", "input"], ["1", "B", "input"]]}},
            "repeats numbers: 1",
        ),
        ({"symbol": "L:S", "layout": {"left": []}}, "needs a width"),
    ],
)
def test_malformed_specs_raise(data: dict[str, object], message: str) -> None:
    with pytest.raises(SpecError, match=message):
        parse_spec(data)


def test_load_spec_parses_toml(tmp_path: Path) -> None:
    path = tmp_path / "spec.toml"
    path.write_text(
        'symbol = "GS_MCU:RP2354B"\n'
        'template = "MCU_RaspberryPi:RP2354A"\n'
        "[fields]\n"
        'Value = "RP2354B"\n'
        '"LCSC ID" = "C39843328"\n'
        "[layout]\n"
        "width = 50.8\n"
        'left = ["A", "", ["B", "C"]]\n'
        "[[graphics.circle]]\n"
        "center = [0, 0]\n"
        "radius = 0.3\n"
    )
    spec = load_spec(path)
    assert spec.symbol == SymbolReference("GS_MCU", "RP2354B")
    assert spec.template == SymbolReference("MCU_RaspberryPi", "RP2354A")
    assert {field.name: field.hidden for field in spec.fields} == {"Value": False, "LCSC ID": True}
    assert spec.layout is not None and spec.layout.sides[Side.LEFT] == ["A", "", ["B", "C"]]
    assert spec.circles[0].radius == 0.3


@pytest.mark.parametrize("height", [None, 15.24])
def test_body_centroid_is_the_origin_and_rotation_keeps_pins_on_grid(height: float | None) -> None:
    placed, body = place_pins(
        pins("A", "B", "C", "D", "E"),
        Layout(
            width=15.24,
            height=height,
            sides={Side.LEFT: ["A", "B"], Side.RIGHT: ["C"], Side.TOP: ["D", "E"]},
        ),
    )
    assert body.start.x == -body.end.x and body.start.y == -body.end.y
    for pin in placed:
        rotated = Point(-pin.position.y, pin.position.x)
        assert on_grid(rotated.x) and on_grid(rotated.y), pin


def test_titles_sit_above_the_body_and_top_pins() -> None:
    placed, body = place_pins(
        pins("A", "B"), Layout(width=10.16, sides={Side.LEFT: ["A"], Side.TOP: ["B"]})
    )
    reference, value = title_positions(placed, body)
    top_pin_end = max(pin.position.y for pin in placed)
    assert reference.x == value.x == 0
    assert reference.y > value.y > top_pin_end


def test_align_puts_a_short_side_at_its_start_or_end() -> None:
    sides: dict[Side, list[str | list[str]]] = {
        Side.LEFT: ["A", "B"],
        Side.RIGHT: ["C", "D", "E", "F", "G"],
        Side.TOP: ["H"],
    }
    for align, expected_a in ((Align.START, 5.08), (Align.END, -2.54)):
        placed, body = place_pins(
            pins(*"ABCDEFGH"),
            Layout(width=10.16, sides=sides, align={Side.LEFT: align, Side.TOP: align}),
        )
        by_name = {pin.name: pin.position for pin in placed}
        assert by_name["A"].y == pytest.approx(expected_a)
        assert by_name["A"].y == pytest.approx(
            max(by_name[name].y for name in "CDEFG") if align is Align.START else by_name["F"].y
        )
        top_x = by_name["H"].x
        assert top_x == pytest.approx(-2.54 if align is Align.START else 2.54)


def test_side_that_overruns_the_body_raises() -> None:
    with pytest.raises(SpecError, match="do not fit the body"):
        place_pins(
            pins(*"ABCDEF"),
            Layout(width=10.16, sides={Side.TOP: list("ABCDEF")}),
        )


def test_align_words_depend_on_the_side() -> None:
    spec = parse_spec(
        {"symbol": "L:S", "layout": {"width": 10.16, "align": {"left": "top", "bottom": "right"}}}
    )
    assert spec.layout is not None
    assert spec.layout.align == {Side.LEFT: Align.START, Side.BOTTOM: Align.END}
    with pytest.raises(SpecError, match="align left must be one of top, center, bottom"):
        parse_spec({"symbol": "L:S", "layout": {"width": 10.16, "align": {"left": "left"}}})
