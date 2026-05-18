from pathlib import Path

from payhorizon.core.config.projects_list import load_projects_list, parse_projects_list


def test_parse_projects_list_skips_blank_and_comments(tmp_path: Path):
    text = """
    # first
    profiles/a.yaml
    
    profiles/b.yaml  
    """
    got = parse_projects_list(text, tmp_path)
    assert got == [str((tmp_path / "profiles" / "a.yaml").resolve()), str((tmp_path / "profiles" / "b.yaml").resolve())]


def test_load_projects_list_resolves_relative_paths(tmp_path: Path):
    sub = tmp_path / "batch"
    sub.mkdir()
    plist = sub / "projects.in"
    plist.write_text("one.yaml\n../root.yaml\n", encoding="utf-8")
    got = load_projects_list(plist)
    assert got[0] == str((sub / "one.yaml").resolve())
    assert got[1] == str((tmp_path / "root.yaml").resolve())


def test_absolute_paths_preserved(tmp_path: Path):
    other = tmp_path / "abs.yaml"
    plist = tmp_path / "p.in"
    plist.write_text(str(other) + "\n", encoding="utf-8")
    assert load_projects_list(plist) == [str(other.resolve())]
