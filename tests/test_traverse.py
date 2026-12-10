import os

import pytest

from portmgr import portmgr


@pytest.fixture
def reset_globals():
    saved = list(portmgr.action_list)
    saved_order = list(portmgr.traversal_order)
    portmgr.action_list.clear()
    portmgr.traversal_order.clear()
    yield
    portmgr.action_list.clear()
    portmgr.action_list.extend(saved)
    portmgr.traversal_order.clear()
    portmgr.traversal_order.extend(saved_order)


def make_leaf(directory):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "docker-compose.yml").write_text("services: {}\n")


def test_traverse_collects_leaves(tmp_path, reset_globals):
    # root/dckrsub.yml -> [a, b]; each is a compose leaf
    make_leaf(tmp_path / "a")
    make_leaf(tmp_path / "b")
    (tmp_path / "dckrsub.yml").write_text("- a\n- b\n")

    portmgr.base_directory = str(tmp_path)
    portmgr.traverse(str(tmp_path))

    relatives = sorted(a["relative"] for a in portmgr.action_list)
    assert relatives == ["a", "b"]


def test_traverse_nested(tmp_path, reset_globals):
    # root -> group -> [x, y]
    (tmp_path / "dckrsub.yml").write_text("- group\n")
    (tmp_path / "group").mkdir()
    (tmp_path / "group" / "dckrsub.yml").write_text("- x\n- y\n")
    make_leaf(tmp_path / "group" / "x")
    make_leaf(tmp_path / "group" / "y")

    portmgr.base_directory = str(tmp_path)
    portmgr.traverse(str(tmp_path))

    relatives = sorted(a["relative"] for a in portmgr.action_list)
    assert relatives == ["group/x", "group/y"]


def test_add_command_dedupes(tmp_path, reset_globals):
    make_leaf(tmp_path / "a")
    portmgr.base_directory = str(tmp_path)

    portmgr.addCommand(str(tmp_path / "a"))
    portmgr.addCommand(str(tmp_path / "a"))

    assert len(portmgr.action_list) == 1


def test_addcommand_relative_dot_uses_basename(tmp_path, reset_globals):
    # When the target equals base_directory, relpath is '.', which is replaced
    # with the directory's basename.
    make_leaf(tmp_path / "stack")
    portmgr.base_directory = str(tmp_path / "stack")

    portmgr.addCommand(str(tmp_path / "stack"))

    assert portmgr.action_list[0]["relative"] == "stack"


def test_parse_sub_names_appends_default():
    assert portmgr.parse_sub_names("dckrsub-host.yml") == ["dckrsub-host.yml", "dckrsub.yml"]
    assert portmgr.parse_sub_names("a.yml, b.yml;c.yml") == ["a.yml", "b.yml", "c.yml", "dckrsub.yml"]


def test_parse_sub_names_no_duplicate_default():
    assert portmgr.parse_sub_names(None) == ["dckrsub.yml"]
    assert portmgr.parse_sub_names("") == ["dckrsub.yml"]
    assert portmgr.parse_sub_names("dckrsub-host.yml,dckrsub.yml") == ["dckrsub-host.yml", "dckrsub.yml"]
    assert portmgr.parse_sub_names("dckrsub.yml dckrsub-host.yml") == ["dckrsub.yml", "dckrsub-host.yml"]


def test_traverse_host_file_and_default_add_up(tmp_path, reset_globals, monkeypatch):
    # The env names only the host file; dckrsub.yml is still followed, in every directory.
    (tmp_path / "dckrsub-host.yml").write_text("- host\n")
    (tmp_path / "dckrsub.yml").write_text("- common\n")
    (tmp_path / "host").mkdir()
    (tmp_path / "host" / "dckrsub.yml").write_text("- a\n")
    make_leaf(tmp_path / "host" / "a")
    (tmp_path / "common").mkdir()
    (tmp_path / "common" / "dckrsub-host.yml").write_text("- b\n")
    (tmp_path / "common" / "dckrsub.yml").write_text("- c\n- b\n")
    make_leaf(tmp_path / "common" / "b")
    make_leaf(tmp_path / "common" / "c")

    monkeypatch.setattr(portmgr, "sub_names", portmgr.parse_sub_names("dckrsub-host.yml"))
    portmgr.base_directory = str(tmp_path)
    portmgr.traverse(str(tmp_path))

    relatives = [a["relative"] for a in portmgr.action_list]
    assert relatives == ["host/a", "common/b", "common/c"]


def test_walk_yields_plain_for_dir_without_sub_or_compose(tmp_path):
    (tmp_path / "dckrsub.yml").write_text("- a\n- _includes\n")
    make_leaf(tmp_path / "a")
    (tmp_path / "_includes").mkdir()

    events = list(portmgr.walk(str(tmp_path), ["dckrsub.yml"]))

    assert events == [
        ("dir", str(tmp_path)),
        ("dir", str(tmp_path / "a")),
        ("stack", str(tmp_path / "a")),
        ("dir", str(tmp_path / "_includes")),
        ("plain", str(tmp_path / "_includes")),
    ]


def test_traverse_adds_only_stacks(tmp_path, reset_globals):
    (tmp_path / "dckrsub.yml").write_text("- a\n- _includes\n")
    make_leaf(tmp_path / "a")
    (tmp_path / "_includes").mkdir()

    portmgr.base_directory = str(tmp_path)
    portmgr.traverse(str(tmp_path))

    assert [a["relative"] for a in portmgr.action_list] == ["a"]
    assert [os.path.basename(d) for d in portmgr.traversal_order] == ["a", "_includes"]


def test_actions_for_plain_dirs_in_walk_order(tmp_path, reset_globals):
    (tmp_path / "dckrsub.yml").write_text("- _includes\n- a\n")
    make_leaf(tmp_path / "a")
    (tmp_path / "_includes").mkdir()

    portmgr.base_directory = str(tmp_path)
    portmgr.traverse(str(tmp_path))

    assert [a["relative"] for a in portmgr.actions_for({'plain_dirs': True})] == ["_includes", "a"]
    assert [a["relative"] for a in portmgr.actions_for({})] == ["a"]
