"""Pick an issue, run the agent on it, and record how it ended."""
import datetime
import fcntl
import json
import shutil
import subprocess as sp
import tempfile
import time
from pathlib import Path

from . import Failure
from .config import open_now, passed
from .git import Mirror
from .github import LABELS, MARK, GitHub, labels
from .host import Host, kill, tail
from .job import Broker, Job
from .proof import clear
from .review import words
from .sandbox import Box, Filter

WAIT = (10, 40, 160, 240)  # minutes after a crash
LOG = 200_000_000  # bytes
PACKET = 80_000  # characters of comments
KEEP = 30  # days


class State:
    """What survives between runs: one record for each open issue, and a list of how runs ended."""

    def __init__(self, folder):
        self.folder = Path(folder)
        (self.folder / "logs").mkdir(parents=True, exist_ok=True)
        self.file, self.events = self.folder / "state.json", self.folder / "events.jsonl"
        self.data = {"issues": {}, "running": None, "started": []}
        if self.file.exists():
            self.data |= json.loads(self.file.read_text())

    def save(self):
        new = self.file.with_suffix(".new")
        new.write_text(json.dumps(self.data, indent=1))
        new.replace(self.file)

    def record(self, number):
        return self.data["issues"].setdefault(str(number), {"tries": 0, "crashes": 0, "next": 0, "notes": ""})

    def forget(self, number):
        self.data["issues"].pop(str(number), None)

    def event(self, issue, kind, text, url):
        with self.events.open("a") as file:
            file.write(json.dumps({"time": time.time(), "issue": issue["number"], "title": issue["title"], "kind": kind,
                                   "text": text, "url": url}) + "\n")

    def since(self, start):
        """The last event of each issue after a time."""
        lines = self.events.read_text().splitlines() if self.events.exists() else []
        return list({item["issue"]: item for item in map(json.loads, lines) if item["time"] > start}.values())

    def tidy(self):
        old = time.time() - KEEP * 86400
        for log in (self.folder / "logs").iterdir():
            if log.stat().st_mtime < old:
                log.unlink()
        if self.events.exists():
            lines = [line for line in self.events.read_text().splitlines() if json.loads(line)["time"] > old]
            self.events.write_text("".join(f"{line}\n" for line in lines))


def lock(folder):
    """Only one run at a time. Return the open file, or None when another run has it."""
    Path(folder).mkdir(parents=True, exist_ok=True)
    file = open(Path(folder) / "lock", "w")
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return None
    return file


def login(item):
    return (item["user"] or {}).get("login", "").lower()


def choose(issues, config, state, now):
    """The issue to work on next, or None."""
    ready = []
    for issue in issues:
        names = labels(issue)
        if login(issue) not in config.owners or names & LABELS.keys():
            continue
        record = state.record(issue["number"])
        if record.pop("parked", None):
            record.update(tries=0, crashes=0, next=0)  # a person took the label off
        if record["next"] <= now:
            ready.append((record["crashes"], not names & set(config.first), issue["number"], issue))
    return min(ready, key=lambda item: item[:3])[3] if ready else None


def packet(config, issue, comments, notes):
    """Everything the agent gets to read at the start. Only the owners have a voice in it."""
    said, size = [], 0
    for item in reversed(comments):
        if login(item) not in config.owners:
            continue
        text = item["body"].replace(MARK, "").strip()
        size += len(text)
        if size > PACKET:
            break
        said.append({"from": "amyrlin" if MARK in item["body"] else "owner", "text": text}
                    | ({"file": item["path"]} if item.get("path") else {}))
    commands = "".join(f"\n- `amyrlin run \"{name}{' VALUE' if item.allow else ''}\"`"
                       + (f" with one of: {', '.join(item.allow)}" if item.allow else "")
                       for name, item in config.commands.items())
    if commands:
        commands = f"\nThe owner also allows these commands outside the sandbox:\n{commands}\n"
    prompt = (Path(__file__).parent / "prompt.md").read_text()
    for name, value in {"@ISSUE@": str(issue["number"]), "@REPO@": config.repo,
                        "@COMMANDS@": commands}.items():
        prompt = prompt.replace(name, value)
    data = {"title": issue["title"], "body": (issue["body"] or "")[:PACKET], "comments": said[::-1]}
    if notes:
        data["notes from the last run"] = notes
    return f"{prompt}\n{json.dumps(data, indent=1, ensure_ascii=False)}\n"


class Loop:
    def __init__(self, config):
        self.config, self.state = config, State(config.folder)
        self.host, self.box = Host(), Box(config.folder, config.mounts)
        self.github = GitHub(config.repo, self.host)
        self.stopping = False
        self.job_host = None
        self.ended = set()  # issues that this run is finished with

    def stop(self, *_):
        self.stopping = True
        if self.job_host:
            self.job_host.stop()

    def say(self, text):
        print(text, flush=True)

    def ready(self):
        """Whether the time, the daily limit and the agents allow another run."""
        now = datetime.datetime.now()
        today = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        self.state.data["started"] = [start for start in self.state.data["started"] if start >= today]
        if (self.state.folder / "paused").exists():
            return "paused"
        if not open_now(self.config.hours, now):
            return f"outside the hours {self.config.hours}"
        if len(self.state.data["started"]) >= self.config.runs:
            return "the limit of runs for today is reached"
        for agent in filter(None, (self.config.worker, self.config.review)):
            if agent.ready and self.host.run(agent.ready, seconds=120)[0]:
                return f"{agent.ready[0]} says that the agent is not ready"
        return None

    def recover(self):
        """A run that ended without a record was interrupted, for example by a power cut."""
        number = self.state.data["running"]
        if number is None:
            return
        try:
            self.github.unlabel(number, "claimed")
            self.crash(self.state.record(number), "The last run was interrupted.")
        except Failure as error:
            if "HTTP 404" not in str(error) and "HTTP 410" not in str(error):
                raise
            self.state.forget(number)  # the issue was deleted
        self.state.data["running"] = None
        self.state.save()

    def crash(self, record, notes):
        record["next"] = time.time() + 60 * WAIT[min(record["crashes"], len(WAIT) - 1)]
        record["crashes"] += 1
        record["notes"] = notes

    def run(self, once=False):
        """Work until nothing is left to do."""
        for agent in filter(None, (self.config.worker, self.config.review)):
            passed(agent)
        self.box.prepare()
        self.state.tidy()
        self.recover()
        owner = self.github.api("user")
        repo = self.github.api("")
        self.main = repo["default_branch"]
        mail = f"{owner['id']}+{owner['login']}@users.noreply.github.com"
        self.identity = {f"GIT_{who}_{key}": value for who in ("AUTHOR", "COMMITTER")
                         for key, value in (("NAME", owner["login"]), ("EMAIL", mail))}
        while not self.stopping:
            reason = self.ready()
            if reason:
                return self.say(f"Nothing started: {reason}.")
            issues = self.github.issues(self.config.label)
            for number in set(self.state.data["issues"]) - {str(issue["number"]) for issue in issues}:
                self.state.forget(number)
            # The list on GitHub can be a minute old and still show an issue that has just been closed.
            fresh = [issue for issue in issues if issue["number"] not in self.ended]
            issue = choose(fresh, self.config, self.state, time.time())
            self.state.save()
            if not issue:
                return self.say("No issue is ready.")
            self.work(issue)
            if once:
                return None

    def work(self, issue):
        """One run on one issue."""
        number = issue["number"]
        record = self.state.record(number)
        self.say(f"#{number} {issue['title']}")
        self.state.data["running"] = number
        self.state.data["started"].append(time.time())
        self.state.save()
        self.github.label(number, "claimed")
        self.job_host = Host()
        mirror = Mirror(self.config, self.box, self.job_host)
        mirror.identity = self.identity
        secrets = {value for agent in filter(None, (self.config.worker, self.config.review))
                   for value in passed(agent).values()}
        job = Job(self.config, issue, record, self.state.save, mirror, GitHub(self.config.repo, self.job_host), secrets)
        try:
            mirror.open(self.main)
            job.prepare()
            comments = self.github.comments(number)
            if job.pull:
                comments += self.github.comments(job.pull["number"], pull=True)
            end, notes = self.agent(job, packet(self.config, issue, comments, record["notes"]), record["tries"] > 0)
        except Failure as error:
            end, notes = "stopped" if self.stopping else "crashed", str(error)
        finally:
            self.job_host.stop()
        self.settle(issue, record, job, end, notes)
        clear(job.work)

    def agent(self, job, prompt, strong):
        """Run the worker in its sandbox. Return how it ended and the notes for a next run."""
        worker = self.config.worker
        home = self.config.folder / "worker"
        home.mkdir(exist_ok=True)
        folder = tempfile.mkdtemp(prefix="amyrlin-")
        log = self.state.folder / "logs" / f"{datetime.datetime.now():%Y%m%d-%H%M%S}-{job.number}.log"
        command, data = words(strong and worker.strong or worker.command, prompt)
        gate, broker = Filter(folder, worker.hosts), Broker(folder, job)
        try:
            with log.open("wb") as output, tempfile.TemporaryFile() as given:
                given.write(data)
                given.seek(0)
                process = sp.Popen(
                    self.box.command(command, read=[(self.config.folder / "git", "/git")],
                                     write=[(home, home), (job.work, "/work")], run=folder, cwd="/work"),
                    stdin=given, stdout=output, stderr=sp.STDOUT, start_new_session=True,
                    env=self.box.env(home, passed(worker), network=True))
                try:
                    end = self.watch(process, job, broker, gate, log)
                finally:
                    kill(process)
                    process.wait()
                    broker.close()
        finally:
            gate.close()
            shutil.rmtree(folder, ignore_errors=True)
        with log.open("rb") as output:
            output.seek(max(0, log.stat().st_size - 20_000))
            text = tail(output.read(), limit=4000)
        notes = [f"It ended: {end}."]
        if broker.refusals:
            notes += ["The last requests that were refused:", *broker.refusals[-3:]]
        if gate.refused:
            notes.append(f"Hosts that the sandbox does not reach: {', '.join(sorted(gate.refused))}.")
            self.say(f"  refused hosts: {', '.join(sorted(gate.refused))}")
        return end, "\n".join([*notes, "The end of its output:", text])

    def watch(self, process, job, broker, gate, log):
        start = moved = asked = time.monotonic()
        size = 0
        while True:
            try:
                code = process.wait(1)
                return "crashed" if code and not broker.count else "unfinished"
            except sp.TimeoutExpired:
                pass
            now = time.monotonic()
            if self.stopping:
                return "stopped"
            if job.done or job.owner:
                # The answer to the last request is out; the agent may still say its last words.
                try:
                    process.wait(60)
                except sp.TimeoutExpired:
                    pass
                return "unfinished"
            new = log.stat().st_size
            if new != size or broker.busy:
                size, moved = new, now
            if new > LOG:
                return "it wrote too much output"
            if now - start > self.config.minutes * 60:
                job.late = True  # a request in progress may end, a new one is refused
                if not broker.busy:
                    return f"it ran longer than {self.config.minutes} minutes"
            if now - max(moved, broker.seen, gate.seen) > self.config.silence * 60:
                return f"it did nothing for {self.config.silence} minutes"
            if now - asked > 60 and not broker.busy:
                asked = now
                try:
                    issue = self.github.issue(job.number)
                except Failure:
                    continue
                if not (job.done or job.owner) and (issue["state"] != "open"
                                                    or self.config.label not in labels(issue)):
                    return "cancelled"

    def settle(self, issue, record, job, end, notes):
        """Write down how the run ended, on GitHub and here."""
        number, url = issue["number"], record.get("url") or issue["html_url"]
        if not job.done and not job.owner and record.get("merged") and record.get("released") and not job.head \
                and end not in ("stopped", "cancelled"):
            self.github.comment(number, f"Merged: {url}")
            self.github.close(number)
            job.done = "merged"
        self.github.unlabel(number, "claimed")
        if job.done or job.owner or end == "cancelled":
            self.ended.add(number)
        if job.done:
            self.state.forget(number)
            self.state.event(issue, "done", job.done, url)
            end = job.done
        elif job.owner:
            record.update(parked=True, notes="", tries=0, crashes=0)
            self.state.event(issue, "owner", job.owner, url)
            end = "waits for a person"
        elif end == "cancelled":
            self.state.forget(number)
        elif end == "stopped":
            record["notes"] = notes
        elif end == "crashed":
            self.crash(record, notes)
            self.state.event(issue, "again", f"the agent did not start or crashed, {record['crashes']} in a row", url)
        else:
            record.update(tries=record["tries"] + 1, crashes=0, notes=notes)
            if record["tries"] >= self.config.attempts:
                self.github.comment(number, f"I stopped after {record['tries']} attempts. Remove the label `stalled` "
                                            "to let me try again; a comment with a hint helps.")
                self.github.label(number, "stalled")
                record["parked"] = True
                self.ended.add(number)
                self.state.event(issue, "stalled", f"gave up after {record['tries']} attempts", url)
            else:
                self.state.event(issue, "again", end, url)
        self.state.data["running"] = None
        self.state.save()
        self.say(f"#{number} {end}")


HEADS = {"owner": "Waiting for you", "stalled": "Stopped", "again": "Will try again", "done": "Done"}


def report(events):
    """The events as text, what needs a person first."""
    parts = []
    for kind, head in HEADS.items():
        found = [item for item in events if item["kind"] == kind]
        if found:
            lines = [f"- {item['title']}: {item['text']}\n  {item['url']}" for item in found]
            parts.append("\n".join([f"{head}:", *lines]))
    return "\n\n".join(parts)
