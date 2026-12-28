"""Show that the tests of a change fail without it and pass with it.

The tests are the agent's own code. They run in a sandbox without network, home or login."""
import re
import shutil
import sys
import time
from pathlib import Path

from . import Failure
from .host import tail

# A test: a file named like one, or anything in a test folder, such as its fixtures.
TEST = re.compile(r"(^|/)(tests?|__tests__|spec)/|"
                  r"(^|/)(test[_-][^/]*|conftest\.py|[^/]*([_-]test|[_-]spec|\.test|\.spec|-fixtures))(\.[a-z]+)?$")
DOCUMENT = re.compile(r"\.(md|rst|txt)$")
SHARE = '[ -e "$1" ] || { mkdir -p "$(dirname "$1")"; ln -s "/work/$1" "$1"; }'
SECONDS = 15 * 60  # for both sides together
SHOWN = 200_000  # bytes of output that are read for one file


def runner(path, tests):
    """The command that runs a test file, or None for a file that is no test by itself."""
    file = Path(path)
    if file.name == "conftest.py" or file.suffix == ".py" and not re.search(r"^test_|_test\.py$", file.name):
        return None
    command = tests.get(file.suffix)
    if not command:
        return None
    names = {"{path}": path, "{dir}": str(file.parent), "{name}": file.name, "{stem}": file.stem}
    if not any(name in word for word in command for name in names):
        return [*command, path]
    return [re.sub(r"\{(path|dir|name|stem)\}", lambda found: names[found[0]], word) for word in command]


def results(path, code, output):
    """The tests that passed, whether none failed, and whether every test ran."""
    summary = output.rpartition("short test summary info")[2]
    passed = set(re.findall(r"^PASSED (.+)$", summary, re.M)) if path.endswith(".py") else set()
    if passed or path.endswith(".py") and "short test summary info" in output:
        return passed, code == 0, code == 0 and not re.search(r"^SKIPPED ", summary, re.M)
    return {path} if code == 0 else set(), code == 0, code == 0


def judge(before, after):
    """Compare the results of the two sides."""
    gained, lost = after[0] - before[0], before[0] - after[0]
    if gained and not lost and after[1] and not before[1]:
        return "proven", f"Tests that fail without the change and pass with it: {len(gained)}."
    if lost:
        return "unproven", f"Tests that pass without the change and not with it: {len(lost)}."
    if after[2] and not gained:
        return "useless", "The changed tests also pass without the change, so they do not show that it works."
    return "unproven", "No test went from failing to passing. Some tests cannot run offline or do not pass."


def prove(mirror, commit, work, config):
    """Return proven, useless or unproven, one sentence and the end of the test output."""
    folder = config.folder / "proof"
    deadline = time.monotonic() + SECONDS
    base = mirror.base(commit)
    changed = [path for _, path in mirror.changes(commit)]
    there = set(mirror.git("ls-tree", "-r", "-z", "--name-only", commit).decode(errors="surrogateescape").split("\0"))
    code = [path for path in changed if not DOCUMENT.search(path) and not TEST.search(path)]
    tests = [path for path in changed if TEST.search(path) and path in there]
    runnable = [path for path in tests if runner(path, config.tests)]
    if not runnable:
        return "unproven", "The change has no test that can run.", ""
    if not code:
        return "unproven", "The change touches only tests and documents.", ""

    def inside(cwd, *command):
        left = deadline - time.monotonic()
        if left <= 0:
            raise Failure(f"the tests took longer than {SECONDS // 60} minutes")
        read = [(mirror.folder, "/git"), *([(work, "/work")] if config.share else [])]
        box = mirror.box.command(["bash", "-o", "pipefail", "-c", f'"$@" 2>&1 | tail -c {SHOWN}', "_", *command],
                                 read=read, write=[(folder, "/proof")], cwd=cwd)
        status, output, _ = mirror.host.run(box, env=mirror.box.env(), seconds=left)
        return status, output.decode(errors="replace")

    def must(cwd, *command):
        status, output = inside(cwd, *command)
        if status:
            raise Failure(f"the test folders could not be prepared: {tail(output, limit=500)}")

    clear(folder)
    folder.mkdir(parents=True)
    try:
        for side, start in (("before", base), ("after", commit)):
            must("/proof", "git", "clone", "-q", "--shared", "--no-checkout", "/git", side)
            must(f"/proof/{side}", "git", "checkout", "-q", "--detach", start)
            if side == "before":
                must("/proof/before", "git", "checkout", "-q", commit, "--", *tests)
            for name in config.share:
                must(f"/proof/{side}", "bash", "-c", SHARE, "_", name)
        sides, shown = [], ""
        for side in ("before", "after"):
            passed, fine, whole = set(), True, True
            for path in runnable:
                status, output = inside(f"/proof/{side}", *runner(path, config.tests))
                good, clean, complete = results(path, status, output)
                passed, fine, whole, shown = passed | good, fine and clean, whole and complete, output
            sides.append((passed, fine, whole))
        return *judge(*sides), tail(shown, limit=1500)
    except Failure as error:
        if mirror.host.stopped:
            raise
        return "unproven", f"Not tested: {error}.", ""
    finally:
        clear(folder)


def clear(folder):
    """Delete a folder that a sandbox wrote, including the parts that it made read-only."""
    def again(function, path, _):
        Path(path).parent.chmod(0o700)
        if not Path(path).is_symlink():
            Path(path).chmod(0o700)
        function(path)
    if folder.exists():
        shutil.rmtree(folder, **{"onexc" if sys.version_info >= (3, 12) else "onerror": again})
