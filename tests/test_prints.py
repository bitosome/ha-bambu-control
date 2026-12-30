"""Reading saved prints and timelapses: facts, names, speed, and hostile files."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from zipfile import ZIP_BZIP2, ZipFile

import pytest

try:
    from .print_files import Filament, SlicedPlate, load, png, save_print
except ImportError:
    from print_files import Filament, SlicedPlate, load, png, save_print

models = load("models")
prints = load("prints")

BOMB = """<?xml version="1.0"?>
<!DOCTYPE config [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]>
<config><plate><metadata key="index" value="&b;"/></plate></config>"""


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "SERIAL" / "prints"
    folder.mkdir(parents=True)
    return folder


@pytest.fixture
def library():
    return prints.PrintLibrary()


@pytest.fixture
def parsed(monkeypatch) -> list[str]:
    """Names of the files that were really opened."""
    opened: list[str] = []
    parse = prints._parse

    def record(root, path, stat):
        opened.append(path.name)
        return parse(root, path, stat)

    monkeypatch.setattr(prints, "_parse", record)
    return opened


def only(library, root):
    listing = library.prints(root)
    assert listing.skipped == 0
    (file,) = listing.prints
    return file


def refused(call, *args) -> str:
    with pytest.raises(models.Refused) as err:
        call(*args)
    return err.value.notice.code


def test_all_facts(library, root) -> None:
    when = datetime(2026, 1, 30, 8, 0, tzinfo=UTC)
    path = save_print(root, "Demo box", saved_at=when)
    assert only(library, root) == models.PrintFile(
        path=f"cache/{path.name}",
        title="Demo box",
        plate_name=None,
        plate=1,
        saved_at=when,
        size=path.stat().st_size,
        seconds=3600,
        grams=24.75,
        filaments=(models.FilamentUse(1, "PETG", "#000000", 24.75, "right", 0.4, "standard"),),
        filament_count=1,
        printer_model="O1D",
        bed_type="textured_plate",
        objects=3,
        has_picture=True,
    )
    assert only(library, root).saved_at.tzinfo is UTC


def test_six_filaments_with_unused_ones_between(library, root) -> None:
    used = (
        Filament(6, "PLA", "#ffffffff", "1.5", nozzle=1),
        Filament(2, "PLA", "#FF0000", "2", nozzle=1, flow="High Flow"),
        Filament(4, "PETG", "none", "3", nozzle=2, diameter="0.60", flow="TPU High Flow"),
    )
    save_print(root, plates=[SlicedPlate(filaments=used, project_filaments=7)])
    file = only(library, root)
    assert file.filament_count == 7
    assert [(f.id, f.side, f.color, f.diameter, f.flow) for f in file.filaments] == [
        (2, "left", "#FF0000", 0.4, "high_flow"),
        (4, "right", None, 0.6, "tpu_high_flow"),
        (6, "left", "#FFFFFF", 0.4, "standard"),
    ]


def test_facts_that_are_missing_stay_unknown(library, root) -> None:
    filament = Filament(grams="", diameter="", flow="Something new", color="")
    plate = SlicedPlate(
        filaments=[filament], seconds="nan", grams="-1", model="", maps="0", bed=None
    )
    save_print(root, plates=[plate], replace={"Metadata/project_settings.config": None})
    file = only(library, root)
    assert (file.seconds, file.grams, file.printer_model, file.bed_type) == (None,) * 4
    assert file.filaments == (models.FilamentUse(1, "PETG", None, None, None, None, None),)


def test_bed_type_from_the_slicer_settings(library, root) -> None:
    settings = '{"curr_bed_type": "High Temp Plate"}'
    replace = {"Metadata/plate_1.json": None, "Metadata/project_settings.config": settings}
    save_print(root, replace=replace)
    assert only(library, root).bed_type == "hot_plate"


@pytest.mark.parametrize(
    ("name", "plate_name", "project", "expected"),
    [
        ("Box_Small parts", "Small parts", "", ("Box", "Small parts")),
        ("Small parts_Box", "Small parts", "", ("Box", "Small parts")),
        ("My_long_box_1 Top", "1 Top", "other", ("My_long_box", "1 Top")),
        ("Box_A-B", "A/-B", "", ("Box", "A-B")),
        ("Box_plate_1", "", "", ("Box", "Plate 1")),
        ("Box_plate_2", "", "", ("Box_plate_2", None)),
        ("Box_v2", "Lid", "Box", ("Box_v2", None)),
        ("Box_v2", "", "Box", ("Box_v2", None)),
        ("Lid", "Lid", "", ("Lid", None)),
        ("_Lid", "Lid", "", ("_Lid", None)),
    ],
)
def test_name_split_only_when_certain(library, root, name, plate_name, project, expected) -> None:
    save_print(root, name, [SlicedPlate(name=plate_name)], project=project)
    file = only(library, root)
    assert (file.title, file.plate_name) == expected


@pytest.mark.parametrize("name", ["Lid_Box &amp; co", "Box &amp; co_Lid"])
def test_name_is_split_with_the_project_title(library, root, name) -> None:
    replace = {"Metadata/model_settings.config": None}
    save_print(root, name.replace("&amp;", "&"), project="Box & co", replace=replace)
    file = only(library, root)
    assert (file.title, file.plate_name) == ("Box & co", "Lid")


def test_only_the_real_size_is_dropped_from_the_name(library, root) -> None:
    path = save_print(root, "Box")
    path.rename(path.with_name("2026-Box.gcode.3mf"))
    assert only(library, root).title == "2026-Box"


def test_second_plate(library, root) -> None:
    save_print(root, plates=[SlicedPlate(index=2)])
    file = only(library, root)
    assert (file.plate, file.has_picture) == (2, True)
    assert library.find(root, file.path, 2) == file
    assert refused(library.find, root, file.path, 1) == "file_missing"


def test_file_with_two_plates(library, root) -> None:
    path = save_print(root, plates=[SlicedPlate(2, name="Lid"), SlicedPlate(1, name="Box")])
    # The picture beside the file is that of plate 2.
    pictures = [(f.plate, f.has_picture) for f in library.prints(root).prints]
    assert pictures == [(1, False), (2, True)]
    path.with_suffix(".png").write_bytes(png(4))
    pictures = [(f.plate, f.has_picture) for f in library.prints(root).prints]
    assert pictures == [(1, True), (2, False)]


def test_picture_path(library, root) -> None:
    path = save_print(root)
    file = only(library, root)
    assert prints.picture_path(file) == f"cache/{path.with_suffix('.png').name}"
    path.with_suffix(".png").unlink()
    file = only(library, root)
    assert (file.has_picture, prints.picture_path(file)) == (False, None)


def test_side_file_first_and_the_3mf_when_it_is_broken(library, root) -> None:
    path = save_print(root)
    side_file = path.with_suffix(".slice_info.config")
    text = side_file.read_text()
    side_file.write_text(text.replace("3600", "99"))
    assert only(library, root).seconds == 99
    for broken in ("", "<config>", "<config/>", BOMB, text + " " * prints.MEMBER_LIMIT):
        side_file.write_text(broken)
        assert only(prints.PrintLibrary(), root).seconds == 3600
    side_file.unlink()
    assert only(prints.PrintLibrary(), root).seconds == 3600


def test_newest_first(library, root) -> None:
    for day in (3, 9, 5):
        save_print(root, f"Day {day}", saved_at=datetime(2026, 12, day, tzinfo=UTC))
    assert [f.title for f in library.prints(root).prints] == ["Day 9", "Day 5", "Day 3"]


def test_files_are_read_once(library, root, parsed) -> None:
    first, second = save_print(root, "One"), save_print(root, "Two")
    broken = root / "broken.3mf"
    broken.write_bytes(b"not a zip")
    assert library.prints(root).skipped == 1
    assert sorted(parsed) == sorted([first.name, second.name, broken.name])
    parsed.clear()
    assert library.prints(root) == library.prints(root)
    library.find(root, f"cache/{first.name}", 1)
    assert parsed == []

    os.utime(first, (5, 5))
    second.unlink()
    listing = library.prints(root)
    assert parsed == [first.name]
    assert [f.saved_at.year for f in listing.prints] == [1970]
    assert set(library._known) == {first, broken}


def test_two_printers_share_one_library(library, root, tmp_path, parsed) -> None:
    other = tmp_path / "OTHER" / "prints"
    save_print(root, "One")
    save_print(other, "Two")
    for folder in (root, other, root, other):
        library.prints(folder)
    assert len(parsed) == 2


def test_missing_folder(library, tmp_path) -> None:
    assert library.prints(tmp_path / "nothing") == prints.Listing((), 0)
    assert library.timelapses(tmp_path / "nothing") == ()


def test_recheck(library, root) -> None:
    path = save_print(root)
    file = only(library, root)
    path.with_suffix(".png").unlink()
    library.recheck(root, file)
    os.utime(path, (5, 5))  # the same size at another time may be another print
    assert refused(library.recheck, root, file) == "file_changed"
    path.write_bytes(b"\0" * file.size)
    os.utime(path, (6, 6))
    assert refused(library.recheck, root, file) == "unreadable"
    path.unlink()
    assert refused(library.recheck, root, file) == "file_missing"


# Hostile and broken files.


@pytest.mark.parametrize(
    "path",
    [
        "",
        ".",
        "cache",
        "../secret.gcode.3mf",
        "cache/../../secret.gcode.3mf",
        "/etc/passwd",
        "cache/missing.gcode.3mf",
        "cache\\x.3mf",
        "cache/\0.3mf",
        "cache/\ud800.3mf",
        "cache/notes.txt",
        "linked/secret.gcode.3mf",
        "cache/link.gcode.3mf",
        "x" * 5000 + ".3mf",
    ],
)
def test_only_files_inside_the_folder(library, root, tmp_path, path) -> None:
    secret = save_print(tmp_path / "outside")
    secret.rename(tmp_path / "SERIAL" / "secret.gcode.3mf")
    (root / "cache").mkdir()
    (root / "cache" / "notes.txt").write_text("x")
    (root / "linked").symlink_to(tmp_path / "SERIAL")
    (root / "cache" / "link.gcode.3mf").symlink_to(tmp_path / "SERIAL" / "secret.gcode.3mf")
    assert refused(library.find, root, path, 1) == "file_missing"
    assert library.prints(root) == prints.Listing((), 0)


def test_absolute_path_inside_the_folder_is_refused(library, root) -> None:
    assert refused(library.find, root, str(save_print(root)), 1) == "file_missing"


def test_folder_behind_a_link(library, root, tmp_path) -> None:
    """The media folder itself may be a link."""
    save_print(root)
    (tmp_path / "media").symlink_to(root)
    file = only(library, tmp_path / "media")
    assert library.find(tmp_path / "media", file.path, 1) == file


def test_hostile_name(library, root) -> None:
    name = "..-$(reboot) \"'<img src=x>\n; rm"
    save_print(root, name)
    file = only(library, root)
    assert file.title == name
    assert library.find(root, file.path, 1) == file


@pytest.mark.parametrize(
    "replace",
    [
        {"Metadata/slice_info.config": BOMB},
        {"Metadata/slice_info.config": BOMB.replace("&b;", "1")},
        {"Metadata/slice_info.config": BOMB.replace("&b;", "1").encode("utf-16")},
        {"Metadata/slice_info.config": "<config>" + " " * prints.MEMBER_LIMIT + "</config>"},
        {"Metadata/slice_info.config": "<config/>"},
        {"Metadata/slice_info.config": None},
        {"Metadata/plate_1.gcode": None},
        {"Metadata/plate_1.json": " " * prints.MEMBER_LIMIT + "{}"},
        {"Metadata/plate_1.json": "[" * 200_000},
        {"Metadata/plate_1.json": "[]"},
        {"Metadata/model_settings.config": BOMB},
    ],
    ids=str,
)
def test_broken_files_are_skipped(library, root, replace) -> None:
    good = save_print(root, "Good")
    path = save_print(root, "Bad", replace=replace, side_files=False)
    listing = library.prints(root)
    assert (len(listing.prints), listing.skipped) == (1, 1)
    assert listing.prints[0].path == f"cache/{good.name}"
    assert refused(library.find, root, f"cache/{path.name}", 1) == "unreadable"


@pytest.mark.parametrize(
    "plate",
    [
        SlicedPlate(filaments=()),
        SlicedPlate(filaments=[Filament(0)]),
        SlicedPlate(filaments=[Filament(33)]),
        SlicedPlate(filaments=[Filament(1), Filament(1)]),
        SlicedPlate(filaments=[Filament(1, type=" ")]),
        SlicedPlate(index=0),
        SlicedPlate(index=10**20),
    ],
)
def test_facts_that_make_no_sense(library, root, plate) -> None:
    save_print(root, plates=[plate], side_files=False)
    assert library.prints(root) == prints.Listing((), 1)


def test_unknown_compression_is_refused(library, root) -> None:
    path = save_print(root, side_files=False)
    with ZipFile(path) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    with ZipFile(path, "w", ZIP_BZIP2) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    assert library.prints(root).skipped == 1


def test_a_long_geometry_is_not_read(library, root) -> None:
    model = '<model><metadata name="Title">Box</metadata>' + "<v/>" * prints.MEMBER_LIMIT
    replace = {"3D/3dmodel.model": model, "Metadata/model_settings.config": None}
    save_print(root, "Box_Lid", replace=replace)
    assert only(library, root).title == "Box"


def test_gcode_is_never_opened(library, root, monkeypatch) -> None:
    opened = []
    member = prints._member
    monkeypatch.setattr(prints, "_member", lambda *a, **k: opened.append(a[1]) or member(*a, **k))
    save_print(root, side_files=False)
    library.prints(root)
    assert opened and not [name for name in opened if name.endswith(".gcode")]


def test_name_that_is_not_text(root) -> None:
    """Such a name could reach neither the card nor the printer; the file counts as skipped."""
    with pytest.raises(UnicodeEncodeError):
        prints._relative(root, root / os.fsdecode(b"\xff.3mf"))


# Timelapses.


def test_timelapses(library, tmp_path) -> None:
    folder = tmp_path / "SERIAL" / "timelapse"
    (folder / "usb").mkdir(parents=True)
    old, new = folder / "video_2026-12-29_10-00-00.mp4", folder / "usb" / "My clip.mp4"
    old.write_bytes(b"12345")
    old.with_suffix(".jpg").write_bytes(b"jpg")
    new.write_bytes(b"123")
    (folder / "notes.txt").write_text("x")
    (folder / "half.mp4.part").write_bytes(b"x")
    (folder / "link.mp4").symlink_to(new)
    os.utime(old, (1000, 1000))
    os.utime(new, (2000, 2000))
    assert library.timelapses(folder) == (
        prints.Timelapse(
            "usb/My clip.mp4",
            "My clip",
            "usb/My clip.mp4",
            datetime.fromtimestamp(2000, UTC),
            3,
            None,
        ),
        prints.Timelapse(
            old.name,
            "Timelapse",
            old.name,
            datetime.fromtimestamp(1000, UTC),
            5,
            "video_2026-12-29_10-00-00.jpg",
        ),
    )
