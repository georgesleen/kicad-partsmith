"""Re-save KiCad library files through ``kicad-cli`` so they match what KiCad writes."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path


def resave_symbol_library(path: Path) -> None:
    """Rewrite the ``.kicad_sym`` file at ``path`` as KiCad saves it.

    # Raises
    subprocess.CalledProcessError if kicad-cli fails; FileNotFoundError without kicad-cli.
    """
    subprocess.run(
        ["kicad-cli", "sym", "upgrade", "--force", str(path)], check=True, capture_output=True
    )


def resave_footprint(path: Path) -> None:
    """Rewrite the footprint at ``path`` as KiCad saves it, upgrading a legacy file.

    # Raises
    subprocess.CalledProcessError if kicad-cli fails; FileNotFoundError without kicad-cli.
    """
    with tempfile.TemporaryDirectory() as scratch:
        source = Path(scratch) / "source.pretty"
        output = Path(scratch) / "output.pretty"
        source.mkdir()
        shutil.copy(path, source / path.name)
        subprocess.run(
            ["kicad-cli", "fp", "upgrade", "--force", "-o", str(output), str(source)],
            check=True,
            capture_output=True,
        )
        (upgraded,) = output.glob("*.kicad_mod")
        shutil.copy(upgraded, path)
