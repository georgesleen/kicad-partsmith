# kicad-partsmith

`partsmith` imports parts from LCSC into your own KiCad library. It names
each symbol and fills its fields with your conventions, and it validates the
whole library.

- Import a symbol, footprint, and 3D model from LCSC through
  [easyeda2kicad](https://github.com/uPesy/easyeda2kicad.py).
- Suggest the symbol name, Value, Description, and Reference from the LCSC
  part data, for part families such as MOSFETs, diodes, inductors, crystals,
  LEDs, and USB-C sockets.
- Add derived resistor and capacitor symbols from an LCSC ID.
- Open each import in KiCad for review, then keep or revert it.
- Validate the required, procurement, and override fields of every symbol.
- Register the libraries and their path variables in KiCad.

## Install

```bash
uv tool install git+https://github.com/georgesleen/kicad-partsmith
```

With Nix:

```bash
nix run github:georgesleen/kicad-partsmith -- --help
```

## Start a library

```bash
partsmith init my-kicad-lib --prefix ACME
cd my-kicad-lib
partsmith setup     # register the libraries with KiCad 10
partsmith import    # import a part from LCSC
```

Libraries get names such as `ACME_Connectors`. The KiCad path variables are
`ACME_SYMBOL_DIR`, `ACME_FOOTPRINT_DIR`, `ACME_3DMODEL_DIR`, and
`ACME_SPICE_MODEL_DIR`. Restart KiCad after `setup`.

## Commands

| Command | What it does |
|---|---|
| `partsmith` | Open the interactive menu |
| `partsmith init` | Create a new, empty library |
| `partsmith import` | Import a part from LCSC |
| `partsmith passive` | Add a derived resistor or capacitor symbol |
| `partsmith validate` | Check the symbol fields |
| `partsmith setup` | Register the libraries and path variables in KiCad |
| `partsmith libraries-md` | Regenerate `LIBRARIES.md`, the symbol index |

`partsmith <command> --help` lists the options of a command. `partsmith`
reads `partsmith.toml` from the current directory or the nearest directory
above it.

## Configuration

`partsmith.toml` holds the conventions of one library. Only
`library_prefix` is required.

```toml
[tool.partsmith]
library_prefix = "ACME"
# symbol_dir = "symbols"
# footprint_dir = "footprints"
# model_dir = "3d-models"
# spice_model_dir = "spice-models"

# Names of the fields that partsmith writes and validates.
[tool.partsmith.fields]
# manufacturer = "Manufacturer"
# mpn = "MPN"
# lcsc_id = "LCSC ID"
# package = "Package"
# validation_override = "Field Validation Override"
# spice_warning_override = "SPICE Warning Override"

# KiCad library table descriptions, by library name without the prefix.
[tool.partsmith.library_descriptions]
# Diodes = "discrete diodes and rectifiers"

# Words that replace name tokens in the generated descriptions.
[tool.partsmith.description_words]
# RF = "radio frequency"

# Part family formats. A table replaces only the keys that it sets.
[tool.partsmith.families.usb_c_socket]
# name = "USB_C_Socket_{capability_short}"
# value = "USB_C_Socket_{capability_short}"
# description = ["USB Type-C receptacle", "{capability}", "{contacts} contacts", "{mounting}"]
# reference = "J"
```

Each family has its own variables. All families also have `mpn`,
`manufacturer`, `lcsc_id`, `package`, and `name_package`. A Description part
that formats to an empty string is dropped. An unknown key, family, or
variable is an error.

`library-categories.toml` maps LCSC categories to the default symbol library.
The importer adds a category when you choose a library for it.

## Development

```bash
nix develop        # or: uv sync
uv run pytest
uv run ruff check src tests && uv run ruff format --check src tests
uv run mypy src
```

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
