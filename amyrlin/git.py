"""The local copy of the repository.

Only this side writes to it, and sandboxes see it read-only. The agent works in a clone of its own.
Git outside the sandbox never opens that clone, because its settings could run any program."""
import fnmatch
import os
import re

from . import Failure
from .host import tail

PACK = 100_000_000  # bytes of one push
SHA = re.compile(r"[0-9a-f]{40,64}")

CLONE = r"""
set -eu
chmod -R u+rwX /work 2>/dev/null || true
find /work -mindepth 1 -delete
git clone -q --shared --no-checkout /git /work
cd /work
git checkout -q -B "$2" "$1"
"""

# Write the files of the agent as one commit and print it as a pack. When the agent merged the newest
# main branch into its clone, that commit becomes the second parent.
STAGE = r"""
set -eu
parent=$1 main=$2 text=$3 merged=
if git -C /work merge-base --is-ancestor "$main" HEAD 2>/dev/null; then merged=yes; fi
export GIT_DIR=/git GIT_WORK_TREE=/work GIT_INDEX_FILE=/tmp/index
export GIT_OBJECT_DIRECTORY=/tmp/objects GIT_ALTERNATE_OBJECT_DIRECTORIES=/git/objects
mkdir /tmp/objects
cd /work
git read-tree "$parent"
git add -A . >&2
tree=$(git write-tree)
second=
if [ -z "$merged" ] || git merge-base --is-ancestor "$main" "$parent"; then :; else second="-p $main"; fi
if [ -z "$second" ] && [ "$tree" = "$(git rev-parse "$parent^{tree}")" ]; then echo same; exit 0; fi
commit=$(git commit-tree "$tree" -p "$parent" $second -m "$text")
echo "$commit"
printf '%s\n^%s\n^%s\n' "$commit" "$parent" "$main" | git pack-objects --revs --stdout -q
"""


def protected(path, rules):
    """Whether a rule covers a path. "docs/" is a folder; anything else is a pattern for a name or a path."""
    path = path.lower()
    for rule in map(str.lower, rules):
        if rule.endswith("/"):
            if path == rule[:-1] or path.startswith(rule):
                return True
        elif fnmatch.fnmatchcase(path, rule) or "/" not in rule and any(
                fnmatch.fnmatchcase(part, rule) for part in path.split("/")):
            return True
    return False


class Mirror:
    def __init__(self, config, box, host, url=None):
        self.config, self.box, self.host = config, box, host
        self.folder = config.folder / "git"
        self.url = url or f"https://github.com/{config.repo}.git"
        self.main, self.identity = None, {}

    def git(self, *args, data=None, limit=20_000_000):
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
        for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"):
            env.pop(name, None)
        code, output, errors = self.host.run(
            ["git", "-c", f"core.hooksPath={os.devnull}", "-c", "credential.helper=",
             "-c", "credential.helper=!gh auth git-credential", "-c", "gc.auto=0",
             "--git-dir", str(self.folder), *args],
            data=data, env=env, limit=limit)
        if code:
            raise Failure(f"git {args[0]} failed: {tail(errors, limit=2000)}")
        return output

    def text(self, *args):
        return self.git(*args).decode(errors="replace").strip()

    def open(self, branch):
        """Make the copy if it is missing and fetch the main branch."""
        self.branch = branch
        if not (self.folder / "HEAD").exists():
            self.folder.mkdir(parents=True, exist_ok=True)
            self.git("init", "-q", "--bare")
        self.git("symbolic-ref", "HEAD", f"refs/heads/{branch}")
        self.update()

    def update(self):
        self.git("fetch", "-q", "--no-tags", self.url, f"+refs/heads/{self.branch}:refs/heads/{self.branch}")
        self.main = self.text("rev-parse", f"refs/heads/{self.branch}")
        return self.main

    def fetch(self, branch):
        """Fetch a branch and return its commit, or None when GitHub does not have it."""
        ref = f"refs/heads/{branch}"
        found = self.text("ls-remote", self.url, ref)
        if not found:
            self.git("update-ref", "-d", ref)
            return None
        self.git("fetch", "-q", "--no-tags", self.url, f"+{ref}:{ref}")
        return self.text("rev-parse", ref)

    def base(self, commit):
        return self.text("merge-base", self.main, commit)

    def inside(self, script, *args, read=(), write=(), limit=1_000_000):
        command = self.box.command(["bash", "-c", script, "_", *args], cwd="/",
                                   read=[(self.folder, "/git"), *read], write=write)
        return self.host.run(command, env=self.box.env(extra=self.identity), limit=limit)

    def clone(self, folder, commit, branch):
        """Give an agent a fresh clone in a folder."""
        folder.mkdir(parents=True, exist_ok=True)
        code, _, errors = self.inside(CLONE, commit, branch, write=[(folder, "/work")])
        if code:
            raise Failure(f"the clone failed: {tail(errors, limit=2000)}")

    def stage(self, folder, parent, text):
        """Take the files of the agent into this copy as a commit on the parent. None means nothing changed."""
        code, output, errors = self.inside(STAGE, parent, self.main, text, read=[(folder, "/work")], limit=PACK)
        if code:
            raise Failure(f"the files could not be read: {tail(errors, limit=2000)}")
        first, _, pack = output.partition(b"\n")
        commit = first.decode(errors="replace")
        if commit == "same":
            return None
        if not SHA.fullmatch(commit):
            raise Failure("the files could not be read")
        self.git("index-pack", "--strict", "--stdin", data=pack)
        parents = self.text("rev-list", "--parents", "-n", "1", commit).split()
        if parents not in ([commit, parent], [commit, parent, self.main]):
            raise Failure("the commit has an unexpected parent")
        self.vet(commit)
        return commit

    def changes(self, commit):
        """The modes and paths that differ from the main branch."""
        items = self.git("diff-tree", "-r", "--raw", "-z", "--no-renames", self.base(commit), commit)
        items = items.decode(errors="surrogateescape").split("\0")
        return [(items[i].split()[1], items[i + 1]) for i in range(0, len(items) - 1, 2)]

    def vet(self, commit):
        """Refuse a commit that touches what only a person may change."""
        for mode, path in self.changes(commit):
            if protected(path, self.config.protected):
                raise Failure(f"{path!r} is protected: only a person may change it")
            if mode == "160000":
                raise Failure(f"{path!r} is a repository inside the repository; remove it or its .git folder")

    def diff(self, commit, *options, limit=20_000_000):
        return self.git("diff", "--no-ext-diff", "--no-textconv", "--no-color", *options, self.base(commit), commit,
                        limit=limit).decode(errors="replace")

    def push(self, branch, commit, old):
        self.git("push", "-q", "--no-verify", f"--force-with-lease=refs/heads/{branch}:{old or ''}", self.url,
                 f"{commit}:refs/heads/{branch}")
        self.git("update-ref", f"refs/heads/{branch}", commit)
