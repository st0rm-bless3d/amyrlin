"""The command line."""
import argparse
import os
import shutil
import signal
import sys
import time
from pathlib import Path

from . import VERSION, Failure
from .config import DEFAULT, load, passed
from .github import LABELS, GitHub
from .host import Host, tail
from .loop import Loop, State, lock, report
from .proof import clear
from .review import ask
from .sandbox import Box


def check(config):
    """Try every part once and say what is missing."""
    host, box, bad = Host(), Box(config.folder, config.mounts), []

    def step(name, task):
        try:
            print(f"ok      {name}{': ' + found if (found := task()) else ''}", flush=True)
        except Failure as error:
            bad.append(name)
            print(f"failed  {name}: {error}", flush=True)

    def tools():
        missing = [name for name in ("bwrap", "git", "gh") if not shutil.which(name)]
        missing += [] if Path("/usr/bin/python3").exists() else ["/usr/bin/python3"]
        if missing:
            raise Failure(f"not installed: {', '.join(missing)}")

    def sandbox():
        box.prepare()
        code, _, errors = host.run(box.command(["git", "--version"]), env=box.env(), seconds=60)
        if code:
            hint = ""
            if Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns").exists():
                hint = "\n        This system may forbid user namespaces; see the README."
            raise Failure(tail(errors, limit=500) + hint)

    github = GitHub(config.repo, host)

    def repository():
        repo = github.api("")
        if not repo.get("permissions", {}).get("push"):
            raise Failure("this login cannot push")
        there = {item["name"] for item in github.api("labels?per_page=100", pages=True)}
        for name, (color, text) in {config.label: ("0e8a16", "Amyrlin may work on this"), **LABELS}.items():
            if name not in there:
                github.api("labels", "POST", {"name": name, "color": color, "description": text})
        return f"{config.repo}, branch {repo['default_branch']}"

    def workflows():
        rights = github.api("actions/permissions/workflow")
        if rights["default_workflow_permissions"] != "read":
            raise Failure("workflows get a token that can write, and they run the code of the agent. "
                          "Set the workflow permissions to read in the Actions settings of the repository")

    def agent(name, settings):
        box.prepare()
        passed(settings)
        if settings.ready and host.run(settings.ready, seconds=120)[0]:
            raise Failure(f"{settings.ready[0]} says that it is not ready")
        (config.folder / "git").mkdir(exist_ok=True)
        (config.folder / name).mkdir(exist_ok=True)
        work = config.folder / "check"
        work.mkdir(exist_ok=True)
        try:
            code, output, errors, refused = ask(config, box, host, settings, "Reply with the single word READY.\n",
                                                work, home=name)
        finally:
            clear(work)
        hosts = f"refused hosts: {', '.join(refused)}" if refused else ""
        if code or "READY" not in output:
            raise Failure(f"exit code {code}. {hosts}\n{tail(output, errors, limit=1000)}\n"
                          f"        Its home is {config.folder / name}; sign it in there.")
        return hosts

    step("programs", tools)
    step("sandbox", sandbox)
    step("GitHub", repository)
    step("workflow permissions", workflows)
    step("worker", lambda: agent("worker", config.worker))
    if config.review:
        step("review", lambda: agent("review", config.review))
    return 1 if bad else 0


def tell(config, send):
    state = State(config.folder)
    now = time.time()
    if not send:
        print(report(state.since(now - 86400)) or "Nothing happened in the last 24 hours.")
        return 0
    if not config.notify:
        raise Failure("notify is not set")
    mark = state.folder / "sent"  # a file of its own, because a run may be writing the state
    text = report(state.since(float(mark.read_text()) if mark.exists() else 0))
    if text:
        code, output, errors = Host().run(config.notify, data=text.encode(), seconds=120)
        if code:
            raise Failure(f"notify failed: {tail(output, errors, limit=1000)}")
    mark.write_text(str(now))
    return 0


def main():
    parser = argparse.ArgumentParser(prog="amyrlin", description="Work through labelled GitHub issues with a coding "
                                                                 "agent while nobody watches.")
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--config", default=DEFAULT, help=f"settings file (default: {DEFAULT})")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("check", help="try every part once and create the labels")
    actions.add_parser("run", help="work until no issue is ready").add_argument(
        "--once", action="store_true", help="stop after one issue")
    actions.add_parser("report", help="show the last 24 hours").add_argument(
        "--send", action="store_true", help="send what is new to the notify command")
    actions.add_parser("pause", help="start no new issue")
    actions.add_parser("resume", help="undo pause")
    options = parser.parse_args()
    os.umask(0o077)
    try:
        config = load(options.config)
        config.folder.mkdir(parents=True, exist_ok=True)
        if options.action == "report":
            return tell(config, options.send)
        if options.action == "pause":
            (config.folder / "paused").touch()
            return 0
        if options.action == "resume":
            (config.folder / "paused").unlink(missing_ok=True)
            return 0
        held = lock(config.folder)
        if not held:
            print("Another run is in progress.")
            return 0 if options.action == "run" else 1
        if options.action == "check":
            return check(config)
        loop = Loop(config)
        for number in (signal.SIGTERM, signal.SIGINT):
            signal.signal(number, loop.stop)
        loop.run(options.once)
        return 0
    except Failure as error:
        print(f"amyrlin: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
