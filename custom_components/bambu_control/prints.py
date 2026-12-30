"""Read the sliced prints and timelapses that the Bambu Lab integration keeps on disk.

Everything here blocks: call it in the executor. The files came from other computers, so nothing
in them is trusted: sizes are limited, XML with a DOCTYPE is refused, links are not followed, and
the G-code is never unpacked.
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from stat import S_ISREG
from threading import Lock
from typing import Any
from xml.etree.ElementTree import Element, TreeBuilder
from xml.parsers import expat
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from .models import LEFT, RIGHT, FilamentUse, Flow, Notice, PrintFile, Refused, Side

_LOGGER = logging.getLogger(__name__)

SIDE_FILE = ".slice_info.config"
PICTURE = ".png"
VIDEOS = (".mp4", ".mov", ".avi")
VIDEO_PICTURES = (".jpg", ".jpeg", ".png")

MEMBER_LIMIT = 4 * 1024 * 1024
TITLE_LIMIT = 64 * 1024  # the title stands before the geometry
MAX_FILAMENTS = 32  # the printer rejects a longer mapping
MAX_PLATES = 999

FILAMENT_MAP: dict[str, Side] = {"1": LEFT, "2": RIGHT}
FLOWS: dict[str, Flow] = {
    "Standard": "standard",
    "High Flow": "high_flow",
    "TPU High Flow": "tpu_high_flow",
}
PLATE_TYPES = {
    "textured_plate": "Textured PEI plate",
    "hot_plate": "Smooth PEI plate",
    "cool_plate": "Cool plate",
    "eng_plate": "Engineering plate",
    "supertack_plate": "Cool plate SuperTack",
}
SLICER_PLATE_TYPES = {
    "Textured PEI Plate": "textured_plate",
    "High Temp Plate": "hot_plate",
    "Cool Plate": "cool_plate",
    "Engineering Plate": "eng_plate",
    "Supertack Plate": "supertack_plate",
}

_TITLE = re.compile(r'<metadata\s+name="Title"\s*>([^<]*)</metadata>')
_COLOR = re.compile(r"(#[0-9A-Fa-f]{6})(?:[0-9A-Fa-f]{2})?")
_VIDEO_NAME = re.compile(r"video[_-][\d_-]+")
_NOT_IN_FILE_NAMES = str.maketrans("", "", '<>[]:/\\|?*"')  # Bambu Studio leaves these out

FILE_MISSING = Notice(
    "file_missing", "This print is no longer saved in Home Assistant. Choose another one."
)
FILE_CHANGED = Notice(
    "file_changed", "The saved file has changed. Open the print again from the list."
)
UNREADABLE = Notice(
    "unreadable", "This file cannot be read. Slice it again and print it from Bambu Studio once."
)


@dataclass(frozen=True, slots=True)
class Timelapse:
    """One saved video."""

    id: str
    title: str
    path: str  # below the printer's `timelapse` folder
    saved_at: datetime
    size: int
    picture_path: str | None


@dataclass(frozen=True, slots=True)
class Listing:
    """All sliced plates, newest first, and how many files could not be read."""

    prints: tuple[PrintFile, ...]
    skipped: int


@dataclass(frozen=True, slots=True)
class _Plate:
    file: PrintFile
    picture_size: int | None  # tells whose picture lies beside a file with several plates


class PrintLibrary:
    """Reads each file once and remembers it until its size or time changes."""

    def __init__(self) -> None:
        self._known: dict[Path, tuple[tuple[int, int], tuple[_Plate, ...]]] = {}
        self._lock = Lock()

    def prints(self, root: Path) -> Listing:
        """Return every sliced plate below `root`, the printer's `prints` folder."""
        found: list[PrintFile] = []
        skipped = 0
        with self._lock:
            paths = set(_files(root, (".3mf",)))
            for path in paths:
                try:
                    found += self._read(root, path)
                except Refused:
                    skipped += 1
            for path in [path for path in self._known if path.is_relative_to(root)]:
                if path not in paths:
                    del self._known[path]
        found.sort(key=lambda file: (-file.saved_at.timestamp(), file.path, file.plate))
        return Listing(tuple(found), skipped)

    def find(self, root: Path, path: str, plate: int) -> PrintFile:
        """Return one plate. Raises Refused file_missing or unreadable."""
        local = local_path(root, path)
        with self._lock:
            plates = self._read(root, local)
        for file in plates:
            if file.plate == plate:
                return file
        raise Refused(FILE_MISSING)

    def recheck(self, root: Path, file: PrintFile) -> None:
        """Raise Refused unless `file` still is what it was, its time included."""
        now = self.find(root, file.path, file.plate)
        if replace(now, has_picture=file.has_picture) != file:
            raise Refused(FILE_CHANGED)

    def timelapses(self, root: Path) -> tuple[Timelapse, ...]:
        """Return every video below `root`, the printer's `timelapse` folder, newest first."""
        found: list[Timelapse] = []
        for path in _files(root, VIDEOS):
            with suppress(OSError, UnicodeError):
                stat = path.lstat()
                name = _relative(root, path)
                pictures = (path.with_suffix(suffix) for suffix in VIDEO_PICTURES)
                picture = next((item for item in pictures if _file_size(item) is not None), None)
                found.append(
                    Timelapse(
                        id=name,
                        title="Timelapse" if _VIDEO_NAME.fullmatch(path.stem) else path.stem,
                        path=name,
                        saved_at=datetime.fromtimestamp(stat.st_mtime, UTC),
                        size=stat.st_size,
                        picture_path=_relative(root, picture) if picture else None,
                    )
                )
        return tuple(sorted(found, key=lambda video: (-video.saved_at.timestamp(), video.path)))

    def _read(self, root: Path, path: Path) -> list[PrintFile]:
        try:
            stat = path.lstat()
        except OSError as err:
            raise Refused(FILE_MISSING) from err
        stamp = (stat.st_size, stat.st_mtime_ns)
        known = self._known.get(path)
        if known is None or known[0] != stamp:
            try:
                plates = _parse(root, path, stat)
            except OSError as err:  # may work next time, so not remembered
                _LOGGER.debug("Could not read %s: %s", path.name, err)
                raise Refused(UNREADABLE) from err
            except Exception as err:  # noqa: BLE001 - a broken file can fail in any way
                _LOGGER.debug("Skipped %s: %r", path.name, err)
                plates = ()
            known = self._known[path] = (stamp, plates)
        if not known[1]:
            raise Refused(UNREADABLE)
        picture = _file_size(path.with_suffix(PICTURE))
        return [
            replace(
                plate.file,
                has_picture=picture is not None and plate.picture_size in (None, picture),
            )
            for plate in known[1]
        ]


def local_path(root: Path, path: str) -> Path:
    """Return where a print lies on disk. Refused for anything that is not a file inside `root`."""
    parts = PurePosixPath(path)
    if "\0" in path or "\\" in path or parts.is_absolute() or ".." in parts.parts:
        raise Refused(FILE_MISSING)
    local = root / parts
    try:
        inside = local.resolve() == root.resolve() / parts  # false behind a link
    except (OSError, ValueError) as err:
        raise Refused(FILE_MISSING) from err
    if not inside or local.suffix.lower() != ".3mf" or _file_size(local) is None:
        raise Refused(FILE_MISSING)
    return local


def picture_path(file: PrintFile) -> str | None:
    """Return the picture's path below the `prints` folder."""
    return str(PurePosixPath(file.path).with_suffix(PICTURE)) if file.has_picture else None


def base_name(path: str) -> str:
    """Return a file's name without folder and without .gcode.3mf."""
    name = PurePosixPath(path).name
    return re.sub(r"(\.gcode)?\.3mf$", "", name, flags=re.IGNORECASE)


def _files(root: Path, suffixes: tuple[str, ...]) -> Iterator[Path]:
    for folder, _, names in os.walk(root):
        for name in names:
            path = Path(folder, name)
            if path.suffix.lower() in suffixes and _file_size(path) is not None:
                yield path


def _file_size(path: Path) -> int | None:
    """Return the size of a real file, None for anything else, links included."""
    try:
        stat = path.lstat()
    except OSError:
        return None
    return stat.st_size if S_ISREG(stat.st_mode) else None


def _relative(root: Path, path: Path) -> str:
    name = path.relative_to(root).as_posix()
    name.encode()  # a name that is not UTF-8 cannot be sent to the card or the printer
    return name


def _parse(root: Path, path: Path, stat: os.stat_result) -> tuple[_Plate, ...]:
    relative = _relative(root, path)
    with ZipFile(path) as archive:
        members = set(archive.namelist())
        plates = _side_file(path) or _xml(_member(archive, "Metadata/slice_info.config")).findall(
            "plate"
        )
        plate_names = _plate_names(archive, members)
        project = _project_title(archive, members)
        name = base_name(relative).removeprefix(f"{stat.st_size}-")
        result = []
        for plate in plates:
            facts = {item.get("key"): item.get("value", "") for item in plate.findall("metadata")}
            index = int(facts["index"])
            if not 1 <= index <= MAX_PLATES or f"Metadata/plate_{index}.gcode" not in members:
                raise ValueError(f"no G-code for plate {index}")
            filaments, count = _filaments(plate, facts.get("filament_maps", "").split())
            title, plate_name = _split_name(name, index, plate_names, project)
            picture = f"Metadata/plate_{index}.png"
            result.append(
                _Plate(
                    PrintFile(
                        path=relative,
                        title=title,
                        plate_name=plate_name,
                        plate=index,
                        saved_at=datetime.fromtimestamp(stat.st_mtime, UTC),
                        size=stat.st_size,
                        seconds=_whole(facts.get("prediction")),
                        grams=_number(facts.get("weight")),
                        filaments=filaments,
                        filament_count=count,
                        printer_model=_text(facts.get("printer_model_id")),
                        bed_type=_bed_type(archive, members, index),
                        objects=sum(
                            item.get("skipped") != "true" for item in plate.findall("object")
                        ),
                    ),
                    archive.getinfo(picture).file_size
                    if len(plates) > 1 and picture in members
                    else None,
                )
            )
    return tuple(result)


def _side_file(path: Path) -> list[Element]:
    """Return the plates from the small file beside the 3mf; none when it is missing or broken."""
    side_file = path.with_suffix(SIDE_FILE)
    size = _file_size(side_file)
    if size is not None and size <= MEMBER_LIMIT:
        with suppress(OSError, ValueError, expat.ExpatError):
            return _xml(side_file.read_bytes()).findall("plate")
    return []


def _filaments(plate: Element, filament_map: list[str]) -> tuple[tuple[FilamentUse, ...], int]:
    """Return the used filaments and how many the project has."""
    used: dict[int, FilamentUse] = {}
    for item in plate.findall("filament"):
        number = int(item.get("id", ""))
        kind = _text(item.get("type"))
        if not 1 <= number <= MAX_FILAMENTS or number in used or not kind:
            raise ValueError("filament list not understood")
        color = _COLOR.fullmatch(item.get("color", ""))
        used[number] = FilamentUse(
            id=number,
            type=kind,
            color=color[1].upper() if color else None,
            grams=_number(item.get("used_g")),
            side=FILAMENT_MAP.get(filament_map[number - 1])
            if number <= len(filament_map)
            else None,
            diameter=_number(item.get("nozzle_diameter")),
            flow=FLOWS.get(item.get("volume_type", "")),
        )
    if not used:
        raise ValueError("no filament is used")
    count = min(max(len(filament_map), *used), MAX_FILAMENTS)
    return tuple(used[number] for number in sorted(used)), count


def _bed_type(archive: ZipFile, members: set[str], index: int) -> str | None:
    if (name := f"Metadata/plate_{index}.json") in members:
        if (bed_type := json.loads(_member(archive, name)).get("bed_type")) in PLATE_TYPES:
            return bed_type
    if (name := "Metadata/project_settings.config") in members:
        return SLICER_PLATE_TYPES.get(json.loads(_member(archive, name)).get("curr_bed_type"))
    return None


def _plate_names(archive: ZipFile, members: set[str]) -> dict[int, str]:
    """Return the names given to the plates in Bambu Studio; empty for a plate without a name."""
    names: dict[int, str] = {}
    if (name := "Metadata/model_settings.config") in members:
        for plate in _xml(_member(archive, name)).findall("plate"):
            facts = {item.get("key"): item.get("value", "") for item in plate.findall("metadata")}
            if number := _whole(facts.get("plater_id")):
                names[number] = facts.get("plater_name", "")
    return names


def _project_title(archive: ZipFile, members: set[str]) -> str:
    if (name := "3D/3dmodel.model") not in members:
        return ""
    head = _member(archive, name, TITLE_LIMIT, whole=False).decode(errors="ignore")
    match = _TITLE.search(head)
    return html.unescape(match[1]) if match else ""


def _split_name(
    name: str, plate: int, plate_names: dict[int, str], project: str
) -> tuple[str, str | None]:
    """Split "<project>_<plate>", in either order, where the file says which part is which."""
    if plate not in plate_names:
        title, plate_name = _parts(name, project)
        return title or name, plate_name
    if known := plate_names[plate]:
        plate_name, title = _parts(name, known)
        return (title, plate_name) if title else (name, None)
    title = name.removesuffix(f"_plate_{plate}")
    return (title, f"Plate {plate}") if title and title != name else (name, None)


def _parts(name: str, known: str) -> tuple[str | None, str | None]:
    """Return the known part of a name and the other one, or nothing."""
    known = known.translate(_NOT_IN_FILE_NAMES).strip()
    if known and name.startswith(f"{known}_"):
        other = name[len(known) + 1 :].strip()
    elif known and name.endswith(f"_{known}"):
        other = name[: -len(known) - 1].strip()
    else:
        return None, None
    return (known, other) if other else (None, None)


def _member(archive: ZipFile, name: str, limit: int = MEMBER_LIMIT, *, whole: bool = True) -> bytes:
    info = archive.getinfo(name)
    # Other compressions can unpack without a limit.
    if info.compress_type not in (ZIP_STORED, ZIP_DEFLATED) or (whole and info.file_size > limit):
        raise ValueError(f"{name} is too large or packed in an unknown way")
    with archive.open(info) as member:
        return member.read(limit)


def _xml(data: bytes) -> Element:
    """Parse tags and attributes. A DOCTYPE, and with it every entity trick, is refused."""

    def refuse(*_: Any) -> None:
        raise ValueError("DOCTYPE in XML")

    tree = TreeBuilder()
    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = refuse
    parser.StartElementHandler = tree.start
    parser.EndElementHandler = tree.end
    parser.Parse(data, True)
    return tree.close()


def _text(value: str | None) -> str | None:
    return " ".join((value or "").split())[:64] or None


def _number(value: str | None) -> float | None:
    with suppress(TypeError, ValueError):
        number = float(value)  # type: ignore[arg-type]
        if 0 <= number < 1e9:  # false for "nan" too
            return number
    return None


def _whole(value: str | None) -> int | None:
    number = _number(value)
    return None if number is None else round(number)
