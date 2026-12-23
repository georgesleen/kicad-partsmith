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
| `partsmith passive` | Add a resistor or capacitor symbol, and start its library if the package is new |
| `partsmith validate` | Check the symbol fields |
| `partsmith setup` | Register the libraries and path variables in KiCad |
| `partsmith libraries-md` | Regenerate `LIBRARIES.md`, the symbol index |
| `partsmith sym` | Build a symbol from a TOML spec, then show, check, or render it |
| `partsmith fp` | Check or fix footprints against the footprint style |

`partsmith <command> --help` lists the options of a command. `partsmith`
reads `partsmith.toml` from the current directory or the nearest directory
above it.

## Symbol specs

`partsmith sym apply SPEC.toml` builds a symbol from a template and a short
TOML spec. It writes the symbol into the library the spec names, then checks
it. Reference pins by name, or by number with a `#` prefix. A name shared by
several pins (such as `IOVDD`) matches them in pin-number order.

```toml
symbol = "GS_MCU:RP2354B"              # the symbol to write
template = "MCU_RaspberryPi:RP2354A"   # copied first; repo or KiCad stock library

[fields]
Value = "RP2354B"                      # Reference and Value show; others hide
"LCSC ID" = "C39843328"
Description = { value = "RP2350 MCU", hidden = true }

[pins]
table = [["1", "IOVDD", "power_in"], ["2", "GPIO0", "bidirectional"]]  # replaces the template pins
rename = { "#59" = "ADC_AVDD" }
type = { RUN = "input" }
alternates = { GPIO0 = ["SPI0_RX:input", "UART0_TX:output"] }

[layout]
width = 50.8          # mm; height is optional
left = ["RUN", "", "SWCLK", "SWDIO"]   # top to bottom; "" leaves a gap
top = ["IOVDD", "IOVDD"]               # left to right
bottom = [["GND", "EP"]]               # a nested list stacks pins; all but the first hide
align = { left = "top" }               # top/center/bottom, or left/center/right; default center

[[graphics.circle]]
center = [0, 0]
radius = 0.3
```

The layout centers the body on the origin and puts every pin end on the
2.54 mm grid, so width and height must be multiples of 5.08 mm. Reference
and Value go above the body. Every pin must be placed, and a side must fit
along the body. A symbol that already
exists is rebuilt only with `--replace`.

`partsmith sym check LIBRARY:SYMBOL` reports pins without pads, pads without
pins, pin ends off the grid, overlapping visible pins, and an off-center
body. `partsmith sym show` lists fields and pins, and `partsmith sym render
-o FILE.png` draws the symbol.

## Footprint style

`partsmith fp check` reports footprints that break the rules in
`[tool.partsmith.footprint]`. `partsmith fp fix` changes them to follow the
rules, then saves them through `kicad-cli` so that the files stay in KiCad's
own form. Both commands take footprint files or `.pretty` directories; with no
arguments they cover the whole library. Every rule is off until you set it.

- `text_size` sets the Reference and Value text. The `${REFERENCE}` text on
  the fabrication layer takes the same size unless the body is too small for
  it; then it takes the largest size that fits.
- `text_thickness` sets the stroke at `text_size`. Smaller text keeps the same
  ratio.
- `pin1_marker` is `"arrow"` or `"dot"`. A footprint with three or more pad
  numbers needs one at pin 1. `fp fix` replaces a marker of the other kind
  and places the new marker beside pad 1, clear of all copper. A hollow
  triangle that points at pad 1 counts as an arrow.

`partsmith fp render FOOTPRINT -o OUT.png` draws a footprint for review.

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

# Footprint rules for partsmith fp. Each rule is off until set.
[tool.partsmith.footprint]
# text_size = 0.6
# text_thickness = 0.15
# pin1_marker = "arrow"
# exclude = ["ACME_Logos.pretty/*"]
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
