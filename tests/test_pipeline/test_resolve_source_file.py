"""Tests for resolve_source_file (open_grid_harbor.validation.dss_validator)
and its use in convert_one/batch.py's folder discovery — makes CYME source
file lookup (Network.txt/Equipment.txt/Load.txt) tolerant of case, since
real-world CYME exports aren't always consistently cased and
some filesystems (e.g. Linux) are case-sensitive.
"""

from __future__ import annotations

from pathlib import Path

from open_grid_harbor import pipeline
from open_grid_harbor.pipeline import convert_one, resolve_source_file
from open_grid_harbor.batch import _iter_input_folders, _skipped_parent_folders


def test_resolve_source_file_returns_the_exact_case_match_when_present(tmp_path):
    (tmp_path / "Load.txt").write_text("data", encoding="utf-8")

    result = resolve_source_file(tmp_path, "Load.txt")

    assert result == tmp_path / "Load.txt"


def test_resolve_source_file_falls_back_to_a_differently_cased_match(tmp_path, monkeypatch):
    """Simulates a case-sensitive filesystem (e.g. Linux) by
    forcing the exact-case lookup to report "not found" even though a
    differently-cased file is actually present on disk, so the test also
    works on case-insensitive filesystems.
    """
    (tmp_path / "load.txt").write_text("data", encoding="utf-8")
    original_exists = Path.exists

    def fake_exists(self):
        if self.name == "Load.txt":
            return False
        return original_exists(self)

    monkeypatch.setattr(Path, "exists", fake_exists)

    result = resolve_source_file(tmp_path, "Load.txt")

    assert result == tmp_path / "load.txt"


def test_resolve_source_file_falls_back_to_the_exact_path_when_nothing_matches(tmp_path):
    result = resolve_source_file(tmp_path, "Load.txt")

    assert result == tmp_path / "Load.txt"


def test_resolve_source_file_accepts_an_alias_list_and_finds_the_plural_name(tmp_path):
    """Regression test: some CYME exports name this file "loads.txt"
    (plural), not "Load.txt"/"load.txt".
    """
    (tmp_path / "loads.txt").write_text("data", encoding="utf-8")

    result = resolve_source_file(tmp_path, ["Load.txt", "Loads.txt"])

    assert result == tmp_path / "loads.txt"


def test_resolve_source_file_prefers_the_first_alias_when_both_exist(tmp_path):
    (tmp_path / "Load.txt").write_text("singular", encoding="utf-8")
    (tmp_path / "some_other_file.txt").write_text("irrelevant", encoding="utf-8")

    result = resolve_source_file(tmp_path, ["Load.txt", "Loads.txt"])

    assert result == tmp_path / "Load.txt"


def test_resolve_source_file_falls_back_to_the_first_alias_path_when_nothing_matches(tmp_path):
    result = resolve_source_file(tmp_path, ["Load.txt", "Loads.txt"])

    assert result == tmp_path / "Load.txt"


def _convert_one_with_fake_reader(source_dir: Path, output_dir: Path, monkeypatch) -> dict[str, Path]:
    captured: dict[str, Path] = {}

    class _FakeReader:
        def __init__(self, network_file, equipment_file, load_file):
            captured["network_file"] = network_file
            captured["equipment_file"] = equipment_file
            captured["load_file"] = load_file

        def get_system(self):
            return object()

    class _FakeWriter:
        def __init__(self, system):
            pass

        def write(self, *args, **kwargs):
            pass

    monkeypatch.setattr(pipeline, "CymeReader", _FakeReader)
    monkeypatch.setattr(pipeline, "Writer", _FakeWriter)

    convert_one(source_dir, output_dir)
    return captured


def test_convert_one_resolves_load_txt_case_insensitively(tmp_path, monkeypatch):
    """End-to-end through convert_one (what batch.py's convertor calls): a
    lowercase load.txt, alongside correctly-cased Network.txt/Equipment.txt,
    must still be found and handed to the CYME reader.
    """
    source_dir = tmp_path / "circuit"
    source_dir.mkdir()
    (source_dir / "Network.txt").write_text("", encoding="utf-8")
    (source_dir / "Equipment.txt").write_text("", encoding="utf-8")
    (source_dir / "load.txt").write_text("", encoding="utf-8")

    captured = _convert_one_with_fake_reader(source_dir, tmp_path / "out", monkeypatch)

    assert captured["network_file"] == source_dir / "Network.txt"
    assert captured["equipment_file"] == source_dir / "Equipment.txt"
    assert captured["load_file"] == source_dir / "load.txt"


def test_convert_one_resolves_loads_txt_plural_name(tmp_path, monkeypatch):
    """Regression test: some CYME exports name this file "loads.txt" (lowercase and plural) rather than
    "Load.txt" — see resolve_source_file_accepts_an_alias_list's own test
    for the direct-unit-level version of this.
    """
    source_dir = tmp_path / "circuit"
    source_dir.mkdir()
    (source_dir / "network.txt").write_text("", encoding="utf-8")
    (source_dir / "equipment.txt").write_text("", encoding="utf-8")
    (source_dir / "loads.txt").write_text("", encoding="utf-8")

    captured = _convert_one_with_fake_reader(source_dir, tmp_path / "out", monkeypatch)

    assert captured["load_file"] == source_dir / "loads.txt"


def test_iter_input_folders_discovers_a_folder_with_lowercase_network_txt(tmp_path, monkeypatch):
    circuit_dir = tmp_path / "some_circuit"
    circuit_dir.mkdir()
    (circuit_dir / "network.txt").write_text("", encoding="utf-8")
    original_exists = Path.exists

    def fake_exists(self):
        if self.name == "Network.txt":
            return False
        return original_exists(self)

    monkeypatch.setattr(Path, "exists", fake_exists)

    found = list(_iter_input_folders(tmp_path))

    assert found == [("some_circuit", circuit_dir)]


def test_iter_input_folders_orders_smallest_network_txt_first(tmp_path):
    """A multi-circuit run should work through fast, small circuits before
    the largest one, so failures/slowness on a huge circuit don't block
    finding out about a small one until last.
    """
    for name, size in [("z_biggest", 300), ("a_smallest", 10), ("m_middle", 100)]:
        folder = tmp_path / name
        folder.mkdir()
        (folder / "Network.txt").write_text("x" * size, encoding="utf-8")

    found = list(_iter_input_folders(tmp_path))

    assert [name for name, _folder in found] == ["a_smallest", "m_middle", "z_biggest"]


def test_iter_input_folders_breaks_a_size_tie_by_folder_name(tmp_path):
    for name in ["z_folder", "a_folder"]:
        folder = tmp_path / name
        folder.mkdir()
        (folder / "Network.txt").write_text("same size", encoding="utf-8")

    found = list(_iter_input_folders(tmp_path))

    assert [name for name, _folder in found] == ["a_folder", "z_folder"]


def test_iter_input_folders_accepts_a_single_circuit_folder(tmp_path):
    """-i may point straight at one circuit, not only at a folder of circuits."""
    circuit_dir = tmp_path / "13_node"
    circuit_dir.mkdir()
    (circuit_dir / "network.txt").write_text("", encoding="utf-8")

    assert list(_iter_input_folders(circuit_dir)) == [("13_node", circuit_dir)]


def test_skipped_parent_folders_reports_models_nested_too_deep(tmp_path):
    for folder in ("circuit", "region/nested_circuit", "notes"):
        (tmp_path / folder).mkdir(parents=True)
    for circuit in ("circuit", "region/nested_circuit"):
        (tmp_path / circuit / "Network.txt").write_text("", encoding="utf-8")

    assert [name for name, _folder in _iter_input_folders(tmp_path)] == ["circuit"]
    assert _skipped_parent_folders(tmp_path) == [tmp_path / "region"]
    assert _skipped_parent_folders(tmp_path / "circuit") == []
