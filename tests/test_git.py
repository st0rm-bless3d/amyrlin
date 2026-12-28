import pytest
from conftest import git, put

from amyrlin import Failure
from amyrlin.config import PROTECTED, Agent, Config
from amyrlin.git import Mirror, protected
from amyrlin.host import Host
from amyrlin.sandbox import Box


@pytest.fixture
def mirror(tmp_path, remote):
    config = Config("owner/thing", Agent(["true"]), state=str(tmp_path / "state"), protected=[*PROTECTED, "deploy/"])
    box = Box(config.folder)
    box.prepare()
    found = Mirror(config, box, Host(), url=str(remote))
    found.open("main")
    found.clone(tmp_path / "work", found.main, "amyrlin/1")
    return found


def test_files_become_a_commit(mirror, tmp_path, remote):
    work = tmp_path / "work"
    assert mirror.stage(work, mirror.main, "x") is None
    put(work, {"new/file": "1", "skip.log": "2"})
    (work / "add.sh").unlink()
    commit = mirror.stage(work, mirror.main, "x")
    assert sorted(path for _, path in mirror.changes(commit)) == ["add.sh", "new/file"]
    mirror.push("amyrlin/1", commit, None)
    assert git(remote, "rev-parse", "amyrlin/1") == commit == mirror.fetch("amyrlin/1")
    assert mirror.fetch("amyrlin/2") is None


def test_the_settings_of_the_clone_never_run_outside(mirror, tmp_path):
    work, trap = tmp_path / "work", tmp_path / "trap"
    put(work, {".git/config": f'[core]\nfsmonitor = "touch {trap};"\nhooksPath = /work/hooks\n'
                              f'[filter "x"]\nclean = touch {trap}\n', ".git/info/attributes": "* filter=x\n",
               "hooks/pre-commit": f"#!/bin/sh\ntouch {trap}\n", "file": "1"})
    commit = mirror.stage(work, mirror.main, "x")
    mirror.push("amyrlin/1", commit, None)
    assert not trap.exists() and mirror.git("show", f"{commit}:file") == b"1"


@pytest.mark.parametrize("path", [
    ".github/workflows/x.yml", ".GitHub/x", "sub/.env.local", ".gitattributes", "deploy/x"])
def test_protected_paths_are_refused(mirror, tmp_path, path):
    put(tmp_path / "work", {path: "x"})
    with pytest.raises(Failure, match="protected"):
        mirror.stage(tmp_path / "work", mirror.main, "x")


def test_a_link_in_the_place_of_a_protected_folder(mirror, tmp_path):
    (tmp_path / "work/deploy").symlink_to("/etc")
    with pytest.raises(Failure, match="protected"):
        mirror.stage(tmp_path / "work", mirror.main, "x")


def test_a_repository_inside_is_refused(mirror, tmp_path):
    inner = tmp_path / "work/inner"
    inner.mkdir()
    git(inner, "init", "-q")
    git(inner, "commit", "-q", "--allow-empty", "-m", "x")
    with pytest.raises(Failure, match="inside the repository"):
        mirror.stage(tmp_path / "work", mirror.main, "x")


def test_work_of_others_survives(mirror, tmp_path, remote):
    """A change that started from an older main must not undo what came later."""
    work, other, start = tmp_path / "work", tmp_path / "other", mirror.main
    git(tmp_path, "clone", "-q", str(remote), "other")
    put(other, {"theirs": "1"})
    git(other, "add", "-A")
    git(other, "commit", "-q", "-m", "theirs")
    git(other, "push", "-q", "origin", "main")
    main = mirror.update()
    put(work, {"mine": "1"})
    first = mirror.stage(work, start, "x")
    assert [path for _, path in mirror.changes(first)] == ["mine"]
    script = "cd /work; git add -A; git commit -q -m x; git fetch -q origin; git merge -q -m m origin/main"
    assert mirror.inside(script, write=[(work, "/work")])[0] == 0
    second = mirror.stage(work, first, "y")
    assert mirror.text("rev-list", "--parents", "-n1", second).split()[1:] == [first, main]
    assert [path for _, path in mirror.changes(second)] == ["mine"]


def test_rules():
    assert protected("a/b/Dockerfile", ["dockerfile"]) and protected("a/x.tf", ["*.tf"])
    assert protected("ops/a.sh", ["ops/*.sh"]) and not protected("deployment/x", ["deploy/"])
