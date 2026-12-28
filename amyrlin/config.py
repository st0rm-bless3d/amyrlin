"""Read the settings file. A key that is unknown or has the wrong type is an error."""
import os
import re
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

from . import Failure

DEFAULT = "~/.config/amyrlin.toml"
PROTECTED = (".github/", ".gitmodules", ".gitattributes", ".env*")
TESTS = {".py": ["python3", "-B", "-m", "pytest", "-q", "-rfEsp", "-p", "no:cacheprovider"],
         ".sh": ["bash"], ".js": ["node", "--test"], ".cjs": ["node", "--test"], ".mjs": ["node", "--test"]}


@dataclass
class Agent:
    command: list[str]
    strong: list[str] = field(default_factory=list)
    hosts: list[str] = field(default_factory=list)
    env: list[str] = field(default_factory=list)
    ready: list[str] = field(default_factory=list)


@dataclass
class Command:
    run: list[str]
    allow: list[str] = field(default_factory=list)
    minutes: int = 10


@dataclass
class Config:
    repo: str
    worker: Agent
    review: Agent | None = None
    owners: list[str] = field(default_factory=list)
    label: str = "amyrlin"
    first: list[str] = field(default_factory=list)
    merge: bool = False
    method: str = "squash"
    checks: list[str] = field(default_factory=list)
    protected: list[str] = field(default_factory=list)
    mounts: list[str] = field(default_factory=list)
    hours: str = ""
    runs: int = 20
    attempts: int = 2
    minutes: int = 180
    silence: int = 15
    after_merge: list[str] = field(default_factory=list)
    notify: list[str] = field(default_factory=list)
    state: str = "~/.local/state/amyrlin"
    share: list[str] = field(default_factory=list)
    tests: dict[str, list[str]] = field(default_factory=dict)
    commands: dict[str, Command] = field(default_factory=dict)

    @property
    def folder(self):
        return Path(self.state)


def words(value):
    return isinstance(value, list) and all(isinstance(item, str) and item for item in value)


def build(kind, data, where=""):
    """Make a settings object from a table and name the first key that is wrong."""
    if not isinstance(data, dict):
        raise Failure(f"[{where.rstrip('.')}] must be a table")
    known = {item.name: item for item in fields(kind)}
    for key, value in data.items():
        if key not in known:
            raise Failure(f"unknown setting: {where}{key}")
        sort = known[key].type
        right = {bool: isinstance(value, bool), str: isinstance(value, str), list[str]: words(value),
                 int: isinstance(value, int) and not isinstance(value, bool) and value > 0}.get(sort, True)
        if not right:
            name = {bool: "true or false", str: "text", int: "a number above zero"}.get(sort, "a list of texts")
            raise Failure(f"{where}{key} must be {name}")
    for key in {"repo", "worker", "command", "run"} & known.keys() - data.keys():
        raise Failure(f"missing setting: {where}{key}")
    return kind(**data)


def load(path=DEFAULT):
    path = Path(path).expanduser()
    try:
        data = tomllib.loads(path.read_text())
    except OSError as error:
        raise Failure(f"cannot read {path}: {error.strerror}") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise Failure(f"{path}: {error}") from None
    for name in ("worker", "review"):
        if name in data:
            data[name] = build(Agent, data[name], f"{name}.")
            if not data[name].command:
                raise Failure(f"{name}.command is empty")
    for name in ("tests", "commands"):
        if not isinstance(data.get(name, {}), dict):
            raise Failure(f"[{name}] must be a table")
    data["commands"] = {name: build(Command, table, f"commands.{name}.")
                        for name, table in data.get("commands", {}).items()}
    for suffix, runner in data.get("tests", {}).items():
        if not suffix.startswith(".") or not words(runner):
            raise Failure(f"tests.{suffix} must be a file extension with a list of texts")
    config = build(Config, data)
    config.tests = {**TESTS, **config.tests}
    return finish(config, path)


def finish(config, path):
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", config.repo):
        raise Failure('repo must look like "owner/name"')
    config.owners = [name.lower() for name in config.owners or [config.repo.split("/")[0]]]
    config.protected = [*PROTECTED, *config.protected]
    if config.method not in ("squash", "merge", "rebase"):
        raise Failure("method must be squash, merge or rebase")
    if config.merge and not config.checks:
        raise Failure('merge = true needs at least one entry in checks, such as "Tests / test"')
    if config.hours:
        window(config.hours)
    for agent in filter(None, (config.worker, config.review)):
        for host in agent.hosts:
            if not re.fullmatch(r"(\*\.)?[a-z0-9-]+(\.[a-z0-9-]+)+", host):
                raise Failure(f"not a host name: {host}")
    for command in config.commands.values():
        if any("{arg}" in word for word in command.run) != bool(command.allow):
            raise Failure("a command needs {arg} in run together with a list of allowed values")
    for name in config.share:
        if name.startswith("/") or ".." in Path(name).parts:
            raise Failure(f"share takes paths inside the repository: {name}")
    home = Path.home().resolve()
    config.state = str(Path(config.state).expanduser().resolve())
    if ":" in config.state:
        raise Failure("state must not contain a colon")
    config.mounts = [str(Path(item).expanduser().absolute()) for item in config.mounts]
    private = [home, Path(config.state), path.resolve(), home / ".ssh", home / ".config/gh", home / ".gnupg"]
    for mount in map(Path, config.mounts):
        if not mount.exists():
            raise Failure(f"mounts: {mount} does not exist")
        real = mount.resolve()
        if any(item.is_relative_to(real) or real.is_relative_to(item) and item != home for item in private):
            raise Failure(f"mounts: {mount} holds private files; name the folder of the tool")
    return config


def window(text):
    """The start and the end of "22:00-07:00" in minutes after midnight."""
    found = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)", text)
    if not found or found.group(1, 2) == found.group(3, 4):
        raise Failure('hours must look like "22:00-07:00"')
    a, b, c, d = map(int, found.groups())
    return a * 60 + b, c * 60 + d


def open_now(text, now):
    if not text:
        return True
    start, end = window(text)
    minute = now.hour * 60 + now.minute
    return start <= minute < end if start < end else minute >= start or minute < end


def passed(agent):
    """The environment variables that an agent may see."""
    missing = [name for name in agent.env if not os.environ.get(name)]
    if missing:
        raise Failure(f"not set in the environment: {', '.join(missing)}")
    return {name: os.environ[name] for name in agent.env}
