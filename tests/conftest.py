import json
import os
import subprocess as sp

import pytest

from amyrlin import config as settings
from amyrlin import loop as loops


def git(folder, *args):
    done = sp.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(folder), *args],
                  capture_output=True, text=True, env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull})
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def put(folder, files):
    for name, text in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


@pytest.fixture
def remote(tmp_path):
    """A repository with a bug, in the place of GitHub."""
    work = tmp_path / "seed"
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    put(work, {"add.sh": "echo $(($1 - $2))\n", "tests/test_old.sh": "true\n", ".gitignore": "*.log\n"})
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "start")
    sp.run(["git", "clone", "-q", "--bare", str(work), str(tmp_path / "remote.git")], check=True)
    return tmp_path / "remote.git"


class FakeGitHub:
    """GitHub in memory. The class holds the data, because a run makes more than one object."""

    def __init__(self, repo=None, host=None):
        pass

    @classmethod
    def reset(cls, remote):
        cls.remote, cls.items, cls.said, cls.pulls = remote, {}, [], []
        cls.waiting, cls.failed, cls.closed = [], [], []

    @classmethod
    def add(cls, number, title="Fix add", body="It subtracts.", login="Owner", names=("amyrlin",)):
        cls.items[number] = {"number": number, "title": title, "body": body, "user": {"login": login}, "state": "open",
                             "labels": [{"name": name} for name in names], "html_url": f"https://example.com/{number}"}

    def api(self, path, *_, **__):
        return {"login": "owner", "id": 1} if path == "user" else {"default_branch": "main"}

    def issues(self, label):
        return [item for item in self.items.values() if item["state"] == "open"
                and label in {name["name"] for name in item["labels"]}]

    def issue(self, number):
        return self.items[number]

    def comments(self, number, pull=False):
        return [{"user": {"login": "owner"}, "body": text} for where, text in self.said if where == number]

    def comment(self, number, text):
        self.said.append((number, text))

    def label(self, number, name):
        self.unlabel(number, name)
        self.items[number]["labels"].append({"name": name})

    def unlabel(self, number, name):
        self.items[number]["labels"] = [item for item in self.items[number]["labels"] if item["name"] != name]

    def close(self, number):
        self.items[number]["state"] = "closed"

    def pull(self, branch, base):
        return next((item for item in self.pulls if item["branch"] == branch and not item["merged"]), None)

    def merged(self, branch):
        return {item["merged"] for item in self.pulls if item["merged"]}

    def open_pull(self, branch, base, title, text):
        self.pulls.append({"branch": branch, "title": title, "body": text, "merged": None,
                           "number": 100 + len(self.pulls), "html_url": f"https://example.com/pull/{len(self.pulls)}"})
        return self.pulls[-1]

    def edit(self, number, title, text):
        self.pulls[number - 100].update(title=title, body=text)

    def checks(self, pull, names):
        return git(self.remote, "rev-parse", self.pulls[pull - 100]["branch"]), self.waiting, self.failed

    def failures(self, head):
        return "the log"

    def merge(self, pull, head, method):
        self.pulls[pull - 100]["merged"] = head
        git(self.remote, "update-ref", "refs/heads/main", head)
        return head

    def delete(self, branch):
        git(self.remote, "update-ref", "-d", f"refs/heads/{branch}")


@pytest.fixture
def make(tmp_path, remote, monkeypatch):
    """Make a loop whose agent is a shell script."""
    FakeGitHub.reset(remote)
    monkeypatch.setattr(loops, "GitHub", FakeGitHub)
    original = loops.Mirror
    monkeypatch.setattr(loops, "Mirror", lambda *args: original(*args, url=str(remote)))

    def build(script, review=None, **more):
        lines = {"repo": "owner/thing", "state": str(tmp_path / "state"), "silence": 1, **more}
        text = "".join(f"{key} = {json.dumps(value)}\n" for key, value in lines.items())
        text += f"[worker]\ncommand = {json.dumps(['bash', '-c', script])}\n"
        if review:
            text += f"[review]\ncommand = {json.dumps(['bash', '-c', review])}\n"
        (tmp_path / "amyrlin.toml").write_text(text)
        return loops.Loop(settings.load(tmp_path / "amyrlin.toml"))
    return build
