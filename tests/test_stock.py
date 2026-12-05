from __future__ import annotations

import json
from pathlib import Path

import pytest

from partsmith.cli import parse_args
from partsmith.config import LibraryConfig
from partsmith.errors import ImportErrorWithExitCode
from partsmith.importer import (
    FootprintLinkChoice,
    SymbolSourceChoice,
    apply_import_plan,
    build_initial_plan,
    build_next_state,
    enrich_plan_with_metadata,
    render_summary,
    stage_converter_output,
    validate_plan,
)
from partsmith.lcsc_api import LCSCPart
from partsmith.stock import (
    StockPaths,
    discover_stock_paths,
    extract_stock_symbol,
    list_stock_footprint_libraries,
    list_stock_footprints,
    list_stock_symbol_libraries,
    list_stock_symbols,
    parse_footprint_reference,
    resolve_stock_footprint_models,
)
from partsmith.symbols import get_first_property_value, parse_symbol_properties
from tests.fakes import ScriptedPrompter

STOCK_CONNECTOR_LIB = """\
(kicad_symbol_lib
\t(version 20241209)
\t(generator "kicad_symbol_editor")
\t(symbol "USB_C_Receptacle_USB2.0_16P"
\t\t(pin_names
\t\t\t(offset 1.016)
\t\t)
\t\t(exclude_from_sim no)
\t\t(in_bom yes)
\t\t(on_board yes)
\t\t(property "Reference" "J"
\t\t\t(at 0 22.225 0)
\t\t\t(effects (font (size 1.27 1.27)))
\t\t)
\t\t(property "Value" "USB_C_Receptacle_USB2.0_16P"
\t\t\t(at 0 19.685 0)
\t\t\t(effects (font (size 1.27 1.27)))
\t\t)
\t\t(property "Footprint" "Connector_USB:USB_C_Receptacle_GCT_USB4085"
\t\t\t(at 0 0 0)
\t\t\t(effects (font (size 1.27 1.27)) (hide yes))
\t\t)
\t\t(property "Datasheet" "~"
\t\t\t(at 0 0 0)
\t\t\t(effects (font (size 1.27 1.27)) (hide yes))
\t\t)
\t\t(property "Description" "USB 2.0-only 16P Type-C Receptacle connector"
\t\t\t(at 0 0 0)
\t\t\t(effects (font (size 1.27 1.27)) (hide yes))
\t\t)
\t\t(symbol "USB_C_Receptacle_USB2.0_16P_0_1"
\t\t\t(rectangle (start -5 5) (end 5 -5))
\t\t)
\t\t(symbol "USB_C_Receptacle_USB2.0_16P_1_1"
\t\t\t(pin passive line (at -7.62 0 0) (length 2.54)
\t\t\t\t(name "VBUS" (effects (font (size 1.27 1.27))))
\t\t\t\t(number "A4" (effects (font (size 1.27 1.27))))
\t\t\t)
\t\t)
\t)
)
"""

STOCK_DERIVED_LIB = """\
(kicad_symbol_lib
\t(version 20241209)
\t(symbol "LDO_Base"
\t\t(exclude_from_sim no)
\t\t(in_bom yes)
\t\t(on_board yes)
\t\t(property "Reference" "U"
\t\t\t(at 0 5.08 0)
\t\t\t(effects (font (size 1.27 1.27)))
\t\t)
\t\t(property "Value" "LDO_Base"
\t\t\t(at 0 2.54 0)
\t\t\t(effects (font (size 1.27 1.27)))
\t\t)
\t\t(property "Footprint" "Package_SO:SOIC-8"
\t\t\t(at 0 0 0)
\t\t\t(effects (font (size 1.27 1.27)) (hide yes))
\t\t)
\t\t(property "Description" "Base LDO"
\t\t\t(at 0 0 0)
\t\t\t(effects (font (size 1.27 1.27)) (hide yes))
\t\t)
\t\t(symbol "LDO_Base_0_1"
\t\t\t(rectangle (start -2.54 2.54) (end 2.54 -2.54))
\t\t)
\t\t(symbol "LDO_Base_1_1"
\t\t\t(pin power_in line (at -5.08 0 0) (length 2.54)
\t\t\t\t(name "IN" (effects (font (size 1.27 1.27))))
\t\t\t\t(number "1" (effects (font (size 1.27 1.27))))
\t\t\t)
\t\t)
\t)
\t(symbol "LDO_3V3"
\t\t(extends "LDO_Base")
\t\t(property "Value" "LDO_3V3"
\t\t\t(at 0 2.54 0)
\t\t\t(effects (font (size 1.27 1.27)))
\t\t)
\t\t(property "Description" "3.3V Fixed LDO"
\t\t\t(at 0 0 0)
\t\t\t(effects (font (size 1.27 1.27)) (hide yes))
\t\t)
\t)
)
"""

STOCK_FOOTPRINT = """\
(footprint "USB_C_Receptacle_GCT_USB4085"
\t(version 20241229)
\t(layer "F.Cu")
\t(model "${KICAD10_3DMODEL_DIR}/Connector_USB.3dshapes/USB_C_Receptacle_GCT_USB4085.stpZ"
\t\t(offset (xyz 0 0 0))
\t\t(scale (xyz 1 1 1))
\t\t(rotate (xyz 0 0 0))
\t)
)
"""

USB_C_PART = LCSCPart(
    lcsc_id="C165948",
    mpn="TYPE-C-31-M-12",
    manufacturer="Korean Hroparts Elec",
    category="USB, DVI, HDMI Connector Assemblies",
    parent_category="Connectors",
    package="SMD",
    description="USB-C Receptacle Connector 16 Position Surface Mount",
    datasheet_url="https://example.com/type-c.pdf",
    attributes={"Number of Contacts": "16", "Mounting Type": "Surface Mount, Right Angle"},
)


def make_stock_tree(root: Path) -> StockPaths:
    sym_dir = root / "stock" / "symbols"
    fp_dir = root / "stock" / "footprints"
    model_dir = root / "stock" / "3dmodels"
    sym_dir.mkdir(parents=True)
    (fp_dir / "Connector_USB.pretty").mkdir(parents=True)
    (model_dir / "Connector_USB.3dshapes").mkdir(parents=True)

    (sym_dir / "Connector.kicad_sym").write_text(STOCK_CONNECTOR_LIB, encoding="utf-8")
    (sym_dir / "Regulator_Linear.kicad_sym").write_text(STOCK_DERIVED_LIB, encoding="utf-8")
    (fp_dir / "Connector_USB.pretty" / "USB_C_Receptacle_GCT_USB4085.kicad_mod").write_text(
        STOCK_FOOTPRINT, encoding="utf-8"
    )
    (model_dir / "Connector_USB.3dshapes" / "USB_C_Receptacle_GCT_USB4085.stpZ").write_bytes(
        b"compressed-step"
    )
    return StockPaths(symbol_dir=sym_dir, footprint_dir=fp_dir, model_dir=model_dir)


def test_discover_stock_paths_from_env(tmp_path: Path) -> None:
    expected = make_stock_tree(tmp_path)
    assert expected.symbol_dir is not None
    assert expected.footprint_dir is not None
    assert expected.model_dir is not None
    found = discover_stock_paths(
        env={
            "KICAD10_SYMBOL_DIR": str(expected.symbol_dir),
            "KICAD10_FOOTPRINT_DIR": str(expected.footprint_dir),
            "KICAD10_3DMODEL_DIR": str(expected.model_dir),
        },
        kicad_config_dir=tmp_path / "empty-config",
        kicad_bin=tmp_path / "no-bin",
    )
    assert found == expected


def test_discover_stock_paths_from_kicad_common_json(tmp_path: Path) -> None:
    expected = make_stock_tree(tmp_path)
    config_dir = tmp_path / "kicad-config"
    config_dir.mkdir()
    (config_dir / "kicad_common.json").write_text(
        json.dumps(
            {
                "environment": {
                    "vars": {
                        "KICAD10_SYMBOL_DIR": str(expected.symbol_dir),
                        "KICAD10_FOOTPRINT_DIR": str(expected.footprint_dir),
                        "KICAD10_3DMODEL_DIR": str(expected.model_dir),
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    found = discover_stock_paths(
        env={},
        kicad_config_dir=config_dir,
        kicad_bin=tmp_path / "no-bin",
    )
    assert found == expected


def test_discover_stock_paths_from_nixos_wrapper_script(tmp_path: Path) -> None:
    expected = make_stock_tree(tmp_path)
    wrapper = tmp_path / "kicad"
    wrapper.write_text(
        "#!/bin/bash\n"
        f"export KICAD10_SYMBOL_DIR=${{KICAD10_SYMBOL_DIR-'{expected.symbol_dir}'}}\n"
        f"export KICAD10_FOOTPRINT_DIR=${{KICAD10_FOOTPRINT_DIR-'{expected.footprint_dir}'}}\n"
        f"export KICAD10_3DMODEL_DIR=${{KICAD10_3DMODEL_DIR-'{expected.model_dir}'}}\n"
        'exec /bin/true "$@"\n',
        encoding="utf-8",
    )
    found = discover_stock_paths(
        env={},
        kicad_config_dir=tmp_path / "empty-config",
        kicad_bin=wrapper,
    )
    assert found == expected


def test_list_stock_libraries_and_items(tmp_path: Path) -> None:
    paths = make_stock_tree(tmp_path)
    assert list_stock_symbol_libraries(paths) == ["Connector", "Regulator_Linear"]
    assert list_stock_symbols("Connector", paths) == ["USB_C_Receptacle_USB2.0_16P"]
    assert list_stock_symbols("Regulator_Linear", paths) == ["LDO_Base", "LDO_3V3"]
    assert list_stock_footprint_libraries(paths) == ["Connector_USB"]
    assert list_stock_footprints("Connector_USB", paths) == ["USB_C_Receptacle_GCT_USB4085"]


def test_extract_stock_symbol_flattens_extends(tmp_path: Path) -> None:
    paths = make_stock_tree(tmp_path)
    block = extract_stock_symbol("Regulator_Linear", "LDO_3V3", paths)
    assert block.name == "LDO_3V3"
    assert "(extends " not in block.text
    assert '(symbol "LDO_3V3_0_1"' in block.text
    assert '(symbol "LDO_3V3_1_1"' in block.text
    assert '(name "IN"' in block.text
    props = parse_symbol_properties(block.text)
    assert get_first_property_value(props, "Value") == "LDO_3V3"
    assert get_first_property_value(props, "Description") == "3.3V Fixed LDO"
    assert get_first_property_value(props, "Footprint") == "Package_SO:SOIC-8"


def test_extract_stock_symbol_rejects_cycle(tmp_path: Path) -> None:
    sym_dir = tmp_path / "syms"
    sym_dir.mkdir()
    (sym_dir / "Bad.kicad_sym").write_text(
        '(kicad_symbol_lib\n\t(symbol "A"\n\t\t(extends "B")\n\t)\n'
        '\t(symbol "B"\n\t\t(extends "A")\n\t)\n)\n',
        encoding="utf-8",
    )
    with pytest.raises(ImportErrorWithExitCode, match="cyclic symbol inheritance"):
        extract_stock_symbol("Bad", "A", StockPaths(symbol_dir=sym_dir))


def test_resolve_stock_footprint_models_finds_exact_and_sibling_and_reports_missing(
    tmp_path: Path,
) -> None:
    paths = make_stock_tree(tmp_path)
    assert paths.model_dir is not None
    (paths.model_dir / "Connector_USB.3dshapes" / "Sibling.step").write_bytes(b"step")
    fp_text = (
        '(footprint "Test"\n'
        '\t(model "${KICAD10_3DMODEL_DIR}/Connector_USB.3dshapes/USB_C_Receptacle_GCT_USB4085.stpZ")\n'
        '\t(model "${KICAD9_3DMODEL_DIR}/Connector_USB.3dshapes/Sibling.wrl")\n'
        '\t(model "${KICAD10_3DMODEL_DIR}/Connector_USB.3dshapes/DoesNotExist.stpZ")\n'
        ")\n"
    )
    found, missing = resolve_stock_footprint_models(fp_text, paths)
    assert [p.name for p in found] == ["USB_C_Receptacle_GCT_USB4085.stpZ", "Sibling.step"]
    assert missing == ["${KICAD10_3DMODEL_DIR}/Connector_USB.3dshapes/DoesNotExist.stpZ"]


def test_parse_footprint_reference() -> None:
    assert parse_footprint_reference("Connector_USB:USB_C") == ("Connector_USB", "USB_C")
    assert parse_footprint_reference("") is None
    assert parse_footprint_reference("NoColon") is None


def test_interactive_stock_symbol_and_footprint_end_to_end(
    repo: LibraryConfig, tmp_path: Path
) -> None:
    paths = make_stock_tree(tmp_path)
    (repo.symbol_path / "GS_Connectors.kicad_sym").write_text(
        '(kicad_symbol_lib\n\t(version 20241209)\n\t(generator "kicad_symbol_editor")\n)\n',
        encoding="utf-8",
    )
    (repo.footprint_path / "GS_Connectors.pretty").mkdir(parents=True)

    # Interactive selections:
    # 1. Symbol -> stock
    # 2. Stock symbol lib -> Connector
    # 3. Stock symbol -> USB_C_Receptacle_USB2.0_16P
    # 4. Target symbol lib -> GS_Connectors
    # 5. Footprint -> stock
    # 6. Stock footprint lib -> default (hinted from stock symbol: Connector_USB!)
    # 7. Stock footprint -> default (hinted from stock symbol: USB_C_Receptacle_GCT_USB4085!)
    # 8. Target footprint lib -> default (GS_Connectors)
    # 9. Import 3D models -> default (True)
    # 10. 3D model dir -> default (3d-models)
    ui = ScriptedPrompter(
        [
            "stock",
            "Connector",
            "USB_C_Receptacle_USB2.0_16P",
            "GS_Connectors",
            "stock",
            None,
            None,
            None,
            "",
            "",
        ]
    )
    plan = build_initial_plan(
        parse_args(["--lcsc-id", "C165948"]),
        state={},
        ui=ui,
        lookup=lambda _lcsc_id: USB_C_PART,
        stock_paths=paths,
    )

    assert plan.symbol_source == SymbolSourceChoice(
        mode="stock",
        stock_library="Connector",
        stock_symbol="USB_C_Receptacle_USB2.0_16P",
    )
    assert plan.footprint_link == FootprintLinkChoice(
        mode="stock",
        stock_library="Connector_USB",
        stock_footprint="USB_C_Receptacle_GCT_USB4085",
    )
    assert not plan.needs_converter
    assert plan.converter_command is None
    assert plan.import_footprint
    assert plan.import_3d

    def fail_if_called(**_kwargs: object) -> None:
        raise AssertionError("easyeda2kicad should not be invoked for stock-only imports")

    artifacts = stage_converter_output(plan, convert=fail_if_called)  # type: ignore[arg-type]
    assert artifacts.converter_result is None
    assert artifacts.symbol_block is not None
    assert artifacts.staged_footprint_name == "USB_C_Receptacle_GCT_USB4085"
    assert [p.name for p in artifacts.staged_model_paths] == ["USB_C_Receptacle_GCT_USB4085.stpZ"]

    metadata_ui = ScriptedPrompter([""] * 9)
    plan = enrich_plan_with_metadata(
        plan=plan, args=parse_args(["--lcsc-id", "C165948"]), artifacts=artifacts, ui=metadata_ui
    )
    assert plan.datasheet == "https://example.com/type-c.pdf"
    validate_plan(plan, artifacts)

    summary = render_summary(plan, artifacts)
    assert "KiCad stock Connector:USB_C_Receptacle_USB2.0_16P" in summary
    assert "KiCad stock Connector_USB:USB_C_Receptacle_GCT_USB4085" in summary

    record = apply_import_plan(plan=plan, artifacts=artifacts, ui=None)
    assert record.symbol is not None
    assert record.footprint is not None
    assert len(record.models) == 1

    copied_fp = (
        repo.footprint_path / "GS_Connectors.pretty" / "USB_C_Receptacle_GCT_USB4085.kicad_mod"
    )
    assert copied_fp.is_file()
    assert "${GS_3DMODEL_DIR}/USB_C_Receptacle_GCT_USB4085.stpZ" in copied_fp.read_text("utf-8")
    assert (repo.model_path / "USB_C_Receptacle_GCT_USB4085.stpZ").is_file()

    sym_text = (repo.symbol_path / "GS_Connectors.kicad_sym").read_text("utf-8")
    assert '"GS_Connectors:USB_C_Receptacle_GCT_USB4085"' in sym_text
    assert '"C165948"' in sym_text

    next_state = build_next_state(plan)
    assert next_state["last_symbol_mode"] == "stock"
    assert next_state["last_stock_symbol_lib"] == "Connector"
    assert next_state["last_stock_footprint_lib"] == "Connector_USB"
    assert next_state["last_stock_footprint_name"] == "USB_C_Receptacle_GCT_USB4085"


def test_non_interactive_stock_footprint_only(repo: LibraryConfig, tmp_path: Path) -> None:
    paths = make_stock_tree(tmp_path)
    (repo.footprint_path / "GS_Connectors.pretty").mkdir(parents=True)
    args = parse_args(
        [
            "--lcsc-id",
            "C165948",
            "--no-symbol",
            "--stock-footprint-lib",
            "Connector_USB",
            "--stock-footprint",
            "USB_C_Receptacle_GCT_USB4085",
            "--footprint-lib",
            "GS_Connectors",
            "--non-interactive",
        ]
    )
    plan = build_initial_plan(args, state={}, ui=None, stock_paths=paths)
    assert not plan.import_symbol
    assert plan.import_footprint
    assert not plan.needs_converter

    artifacts = stage_converter_output(plan)
    validate_plan(plan, artifacts)
    record = apply_import_plan(plan=plan, artifacts=artifacts, ui=None)
    assert record.symbol is None
    assert record.footprint is not None
    assert (
        repo.footprint_path / "GS_Connectors.pretty" / "USB_C_Receptacle_GCT_USB4085.kicad_mod"
    ).is_file()


def test_stock_flag_conflicts(repo: LibraryConfig) -> None:
    with pytest.raises(ImportErrorWithExitCode, match="conflicts with --no-symbol"):
        build_initial_plan(
            parse_args(
                [
                    "--lcsc-id",
                    "C165948",
                    "--symbol-source",
                    "stock",
                    "--no-symbol",
                    "--non-interactive",
                ]
            ),
            state={},
            ui=None,
        )
    with pytest.raises(ImportErrorWithExitCode, match="conflicts with --no-footprint"):
        build_initial_plan(
            parse_args(
                [
                    "--lcsc-id",
                    "C165948",
                    "--symbol-lib",
                    "GS_Connectors",
                    "--footprint-link-mode",
                    "stock",
                    "--no-footprint",
                    "--non-interactive",
                ]
            ),
            state={},
            ui=None,
        )


def test_xt_connector_family_suggests_real_c98732() -> None:
    from partsmith.families import suggest_for_part

    c98732 = LCSCPart(
        lcsc_id="C98732",
        manufacturer="Changzhou Amass Elec",
        mpn="XT60PW-M",
        description="PCB Connector  XT60PW-M  2-Pin Right Angle Male Plug for LiPo Battery",
        datasheet_url="https://datasheet.lcsc.com/datasheet/pdf/e258.pdf?productCode=C98732",
        package="-",
        category="Power Connectors",
        parent_category="Industrial control electrical",
        attributes={
            "colour": "Yellow",
            "Connector type": "Horizontal plug",
            "interface form": "Male",
        },
    )
    suggestion = suggest_for_part(c98732)
    assert suggestion is not None
    assert suggestion.name == "XT60_M_Horizontal"
    assert suggestion.value == "XT60_M_Horizontal"
    assert suggestion.description == "Horizontal XT60 Male Connector"
    assert suggestion.reference == "J"
    assert suggestion.package == "XT60"

    vertical_xt60 = LCSCPart(
        lcsc_id="C98733",
        manufacturer="Changzhou Amass Elec",
        mpn="XT60-M.",
        description="XT60 Male Connector",
        datasheet_url="https://example.com/c98733.pdf",
        package="-",
        category="Battery Connectors",
        parent_category="Connectors",
    )
    vertical = suggest_for_part(vertical_xt60)
    assert vertical is not None
    assert vertical.name == "XT60_M_Vertical"
    assert vertical.description == "Vertical XT60 Male Connector"
    assert vertical.package == "XT60"


def test_copy_existing_repo_symbol_preserves_shape_and_overrides_without_leaking_old_part(
    repo: LibraryConfig,
) -> None:
    (repo.symbol_path / "GS_Connectors.kicad_sym").write_text(
        "(kicad_symbol_lib\n"
        "\t(version 20241209)\n"
        '\t(generator "kicad_symbol_editor")\n'
        '\t(symbol "XT60_M"\n'
        "\t\t(exclude_from_sim no)\n"
        "\t\t(in_bom yes)\n"
        "\t\t(on_board yes)\n"
        '\t\t(property "Reference" "J" (at 0 6.35 0) (effects (font (size 1.27 1.27))))\n'
        '\t\t(property "Value" "XT60_M" (at 0 -6.35 0) (effects (font (size 1.27 1.27))))\n'
        '\t\t(property "Footprint" "GS_Connectors:XT60_M_VERTICAL" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
        '\t\t(property "Datasheet" "https://old.example/C98733.pdf" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
        '\t\t(property "Description" "Vertical XT60 Male Connector" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
        '\t\t(property "Manufacturer" "Old Mfr" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
        '\t\t(property "MPN" "XT60-M." (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
        '\t\t(property "LCSC ID" "C98733" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
        '\t\t(property "Package" "XT60" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
        '\t\t(property "SPICE Warning Override" "Connector" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
        '\t\t(symbol "XT60_M_1_1"\n'
        "\t\t\t(polyline (pts (xy -2.54 5.08) (xy 2.54 5.08)))\n"
        '\t\t\t(pin power_out line (at 5.08 -2.54 180) (length 2.54) (name "-" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))\n'
        "\t\t)\n"
        "\t)\n"
        ")\n",
        encoding="utf-8",
    )
    (repo.footprint_path / "GS_Connectors.pretty").mkdir(parents=True)
    (repo.footprint_path / "GS_Connectors.pretty" / "CONN-TH_XT60PW-M.kicad_mod").write_text(
        '(footprint "CONN-TH_XT60PW-M"\n\t(version 20241229)\n)\n',
        encoding="utf-8",
    )

    c98732 = LCSCPart(
        lcsc_id="C98732",
        manufacturer="Changzhou Amass Elec",
        mpn="XT60PW-M",
        description="PCB Connector  XT60PW-M  2-Pin Right Angle Male Plug for LiPo Battery",
        datasheet_url="https://datasheet.lcsc.com/C98732.pdf",
        package="-",
        category="Power Connectors",
        parent_category="Industrial control electrical",
        attributes={"Connector type": "Horizontal plug", "interface form": "Male"},
    )
    # 1. Symbol -> existing, 2. Existing lib -> GS_Connectors, 3. Existing symbol -> XT60_M
    # 4. Target lib -> default (GS_Connectors), 5. Footprint -> existing
    # 6. Existing fp lib -> default (GS_Connectors), 7. Existing fp -> CONN-TH_XT60PW-M
    ui = ScriptedPrompter(
        ["existing", "GS_Connectors", "XT60_M", None, "existing", None, "CONN-TH_XT60PW-M"]
    )
    plan = build_initial_plan(
        parse_args(["--lcsc-id", "C98732"]),
        state={},
        ui=ui,
        lookup=lambda _lcsc_id: c98732,
    )
    assert plan.symbol_source == SymbolSourceChoice(
        mode="existing", existing_library="GS_Connectors", existing_symbol="XT60_M"
    )
    assert not plan.needs_converter

    artifacts = stage_converter_output(plan)
    plan = enrich_plan_with_metadata(
        plan=plan,
        args=parse_args(["--lcsc-id", "C98732"]),
        artifacts=artifacts,
        ui=ScriptedPrompter([""] * 9),
    )
    assert plan.symbol_name == "XT60_M_Horizontal"
    assert plan.value == "XT60_M_Horizontal"
    assert plan.description == "Horizontal XT60 Male Connector"
    assert plan.manufacturer == "Changzhou Amass Elec"
    assert plan.mpn == "XT60PW-M"
    assert plan.datasheet == "https://datasheet.lcsc.com/C98732.pdf"
    assert plan.package == "XT60"
    assert plan.spice_warning_override == "Connector"

    validate_plan(plan, artifacts)
    apply_import_plan(plan=plan, artifacts=artifacts, ui=None)

    sym_text = (repo.symbol_path / "GS_Connectors.kicad_sym").read_text("utf-8")
    assert '(symbol "XT60_M_Horizontal"' in sym_text
    assert '(symbol "XT60_M_Horizontal_1_1"' in sym_text
    assert "(polyline (pts (xy -2.54 5.08) (xy 2.54 5.08)))" in sym_text
    assert '"GS_Connectors:CONN-TH_XT60PW-M"' in sym_text


def test_custom_symbol_name_becomes_default_value_and_cleans_description_spaces(
    repo: LibraryConfig,
) -> None:
    (repo.symbol_path / "GS_Misc.kicad_sym").write_text(
        '(kicad_symbol_lib\n\t(symbol "Orig"\n'
        '\t\t(property "Reference" "U" (at 0 0 0) (effects (font (size 1.27 1.27))))\n'
        '\t\t(property "Value" "Orig" (at 0 0 0) (effects (font (size 1.27 1.27))))\n'
        "\t)\n)\n",
        encoding="utf-8",
    )
    misc_part = LCSCPart(
        lcsc_id="C12345",
        manufacturer="Acme",
        mpn="WIDGET-1",
        description="Special   Widget   Module",
        datasheet_url="https://example.com/widget.pdf",
        package="-",
        category="Unknown Category",
        parent_category="Misc",
    )
    plan = build_initial_plan(
        parse_args(
            [
                "--lcsc-id",
                "C12345",
                "--existing-symbol-lib",
                "GS_Misc",
                "--existing-symbol",
                "Orig",
                "--symbol-lib",
                "GS_Misc",
                "--no-footprint",
                "--non-interactive",
            ]
        ),
        state={},
        ui=None,
    )
    plan.part = misc_part
    artifacts = stage_converter_output(plan)
    # User enters custom Symbol name "Custom_Widget", then accepts defaults for the rest
    metadata_ui = ScriptedPrompter(["Custom_Widget", "", "", "", "", "", "QFN-16", "", ""])
    plan = enrich_plan_with_metadata(
        plan=plan, args=parse_args(["--lcsc-id", "C12345"]), artifacts=artifacts, ui=metadata_ui
    )
    assert plan.symbol_name == "Custom_Widget"
    assert plan.value == "Custom_Widget"
    assert plan.description == "Special Widget Module"


def test_escape_navigates_back_through_stock_pickers(repo: LibraryConfig, tmp_path: Path) -> None:
    paths = make_stock_tree(tmp_path)
    (repo.symbol_path / "GS_Connectors.kicad_sym").write_text(
        '(kicad_symbol_lib\n\t(version 20241209)\n\t(generator "kicad_symbol_editor")\n)\n',
        encoding="utf-8",
    )
    # 1. Symbol -> stock
    # 2. Stock symbol lib -> Regulator_Linear
    # 3. Stock symbol -> __back__ (back to stock symbol lib!)
    # 4. Stock symbol lib -> Connector
    # 5. Stock symbol -> USB_C_Receptacle_USB2.0_16P
    # 6. Target symbol lib -> GS_Connectors
    # 7. Footprint -> stock
    # 8. Stock fp lib -> __back__ (back to Footprint mode!)
    # 9. Footprint -> none
    ui = ScriptedPrompter(
        [
            "stock",
            "Regulator_Linear",
            "__back__",
            "Connector",
            "USB_C_Receptacle_USB2.0_16P",
            "GS_Connectors",
            "stock",
            "__back__",
            "none",
        ]
    )
    plan = build_initial_plan(
        parse_args(["--lcsc-id", "C165948"]),
        state={},
        ui=ui,
        lookup=lambda _lcsc_id: USB_C_PART,
        stock_paths=paths,
    )
    assert plan.symbol_source == SymbolSourceChoice(
        mode="stock",
        stock_library="Connector",
        stock_symbol="USB_C_Receptacle_USB2.0_16P",
    )
    assert plan.footprint_link == FootprintLinkChoice(mode="none")
