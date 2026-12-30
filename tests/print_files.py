"""Makes small sliced files like the ones the Bambu Lab integration keeps. All names are made up.

`save_print` writes prints/cache/<size>-<name>.gcode.3mf with the picture and the slice facts
beside it. `load` imports the pure modules, with or without Home Assistant installed.
"""

from __future__ import annotations

import importlib
import os
import struct
import sys
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path
from types import ModuleType
from xml.sax.saxutils import escape, quoteattr
from zipfile import ZIP_DEFLATED, ZipFile

PACKAGE = Path(__file__).parents[1] / "custom_components" / "bambu_control"


def load(name: str) -> ModuleType:
    """Import a module of Bambu Control without running the package's own Home Assistant code."""
    if "bambu_control_pure" not in sys.modules:
        package = ModuleType("bambu_control_pure")
        package.__path__ = [str(PACKAGE)]
        sys.modules["bambu_control_pure"] = package
    return importlib.import_module(f"bambu_control_pure.{name}")


@dataclass(frozen=True)
class Filament:
    """A used filament. `nozzle` 1 = left, 2 = right, as in the file."""

    id: int = 1
    type: str = "PETG"
    color: str = "#000000"
    grams: str = "24.75"
    nozzle: int = 2
    diameter: str = "0.40"
    flow: str = "Standard"


@dataclass(frozen=True)
class SlicedPlate:
    """One plate inside a file. `project_filaments` counts the unused ones too."""

    index: int = 1
    filaments: Sequence[Filament] = (Filament(),)
    project_filaments: int = 1
    name: str = ""
    seconds: str = "3600"
    grams: str = "24.75"
    model: str = "O1D"
    bed: str | None = "textured_plate"
    objects: Sequence[str] = ("Lid", "Box", "Clip")
    maps: str | None = None  # replaces the worked out filament_maps


def png(width: int = 4, color: tuple[int, int, int] = (40, 90, 200)) -> bytes:
    """Return a real one-coloured picture."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    rows = (b"\0" + bytes(color) * width) * width
    header = struct.pack(">IIBBBBB", width, width, 8, 2, 0, 0, 0)
    start = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
    return start + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def picture(plate: SlicedPlate) -> bytes:
    """Return the plate's picture; every plate has one of its own size."""
    return png(min(4 * plate.index, 64))


def slice_info(plates: Sequence[SlicedPlate]) -> str:
    """Return Metadata/slice_info.config."""
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', "<config>", "<header>"]
    lines += ['<header_item key="X-BBL-Client-Version" value="02.09.00.00"/>', "</header>"]
    for plate in plates:
        sides = {item.id: item.nozzle for item in plate.filaments}
        count = range(1, plate.project_filaments + 1)
        maps = " ".join(str(sides.get(number, 1)) for number in count)
        facts = {
            "index": plate.index,
            "printer_model_id": plate.model,
            "nozzle_diameters": "0.4,0.4",
            "prediction": plate.seconds,
            "weight": plate.grams,
            "filament_maps": maps if plate.maps is None else plate.maps,
        }
        lines.append("<plate>")
        lines += [f'<metadata key="{k}" value={quoteattr(str(v))}/>' for k, v in facts.items()]
        lines += [
            f'<object identify_id="{100 + n}" name={quoteattr(name)} skipped="false"/>'
            for n, name in enumerate(plate.objects)
        ]
        lines += [
            f'<filament id="{f.id}" tray_info_idx="GFG99" type={quoteattr(f.type)}'
            f' color="{f.color}" used_m="8.25" used_g="{f.grams}" group_id="{f.nozzle - 1}"'
            f' nozzle_diameter="{f.diameter}" volume_type="{f.flow}"/>'
            for f in plate.filaments
        ]
        lines.append("</plate>")
    return "\n".join([*lines, "</config>"])


def make_3mf(
    plates: Sequence[SlicedPlate] = (SlicedPlate(),),
    *,
    project: str = "",
    replace: Mapping[str, bytes | str | None] | None = None,
) -> bytes:
    """Return a sliced file. `replace` changes members; None leaves one out."""
    settings = "".join(
        f'<plate><metadata key="plater_id" value="{plate.index}"/>'
        f'<metadata key="plater_name" value={quoteattr(plate.name)}/></plate>'
        for plate in plates
    )
    members: dict[str, bytes | str | None] = {
        "3D/3dmodel.model": f'<model><metadata name="Title">{escape(project)}</metadata></model>',
        "Metadata/slice_info.config": slice_info(plates),
        "Metadata/model_settings.config": f"<config>{settings}</config>",
        "Metadata/project_settings.config": '{"curr_bed_type": "Textured PEI Plate"}',
    }
    for plate in plates:
        bed = f'"{plate.bed}"' if plate.bed else "null"
        members[f"Metadata/plate_{plate.index}.json"] = f'{{"bbox_objects": [], "bed_type": {bed}}}'
        members[f"Metadata/plate_{plate.index}.gcode"] = "G28\n"
        members[f"Metadata/plate_{plate.index}.png"] = picture(plate)
    out = BytesIO()
    with ZipFile(out, "w", ZIP_DEFLATED) as archive:
        for name, data in {**members, **(replace or {})}.items():
            if data is not None:
                archive.writestr(name, data)
    return out.getvalue()


def save_print(
    prints: Path,
    name: str = "Box_Small parts",
    plates: Sequence[SlicedPlate] = (SlicedPlate(),),
    *,
    project: str = "",
    replace: Mapping[str, bytes | str | None] | None = None,
    side_files: bool = True,
    saved_at: datetime | None = None,
) -> Path:
    """Write a print below `prints` and return its path. The size stands in its name."""
    data = make_3mf(plates, project=project, replace=replace)
    path = prints / "cache" / f"{len(data)}-{name}.gcode.3mf"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if side_files:
        path.with_suffix(".png").write_bytes(picture(plates[0]))
        path.with_suffix(".slice_info.config").write_text(slice_info(plates))
    if saved_at:
        os.utime(path, (saved_at.timestamp(), saved_at.timestamp()))
    return path
