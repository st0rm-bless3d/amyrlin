"""What an agent may ask for. Everything that needs a login or the host happens here, outside the sandbox."""
import json
import shlex
import socket
import sys
import threading
import time
import traceback
from pathlib import Path

from . import Failure, proof
from .git import protected
from .host import tail
from .review import review

TEXT = 60_000  # characters of one argument
REVIEWS = 3
COMMENTS = 20
WAITS = "The change now waits for a person. Stop here."


class Job:
    """One issue during one run. The record survives the run; see State in loop.py."""

    def __init__(self, config, issue, record, save, mirror, github, secrets=()):
        self.config, self.issue, self.record, self.save = config, issue, record, save
        self.mirror, self.github, self.secrets = mirror, github, [item for item in secrets if len(item) >= 8]
        self.number, self.branch = issue["number"], f"amyrlin/{issue['number']}"
        self.work = config.folder / "work"
        self.head = self.remote = self.pull = None
        self.owner = self.done = None  # why a person is needed; how the issue ended
        self.reviews = self.comments = 0
        self.late = False  # the time is over
        self.stale = False  # the clone is older than a change that was merged from it

    def prepare(self):
        """Fetch the branch of an earlier run, or start from the main branch, and give the agent its clone."""
        self.remote = self.head = self.mirror.fetch(self.branch)
        if self.head and self.head in self.github.merged(self.branch):
            self.head = None
        if self.head:
            self.pull = self.github.pull(self.branch, self.mirror.branch)
        self.start = self.head or self.mirror.main
        self.mirror.clone(self.work, self.start, self.branch)

    def clean(self, text):
        if any(secret in text for secret in self.secrets):
            raise Failure("this contains a secret from the environment")
        return text

    def ask(self, action, arg):
        method = getattr(self, f"do_{action}", None)
        if not method:
            names = ", ".join(name[3:] for name in dir(self) if name.startswith("do_"))
            raise Failure(f"unknown action; there are: {names}")
        if len(arg) > TEXT:
            raise Failure(f"the text is longer than {TEXT:,} characters")
        if self.owner or self.done:
            raise Failure("the work on this issue has ended")
        if self.late:
            raise Failure("the time for this run is over")
        return method(arg.strip())

    def do_check(self, arg):
        paths = [path.removeprefix("/work/").removeprefix("./") for path in shlex.split(arg)]
        found = [path for path in paths if protected(path, self.config.protected)]
        if found:
            raise Failure(f"protected, only a person may change: {' '.join(found)}")
        return "You may change these."

    def do_update(self, _):
        main = self.mirror.update()
        if self.stale:
            self.start, self.stale = main, False
            self.mirror.clone(self.work, main, self.branch)
            return "/work is a fresh clone of the main branch."
        name = self.mirror.branch
        return f"The main branch is at {main[:12]}. Commit your work, then: git fetch origin && git merge origin/{name}"

    def do_push(self, arg):
        if self.stale:
            raise Failure("the change is merged; run update for a fresh clone before you change more")
        text = self.clean(arg or self.issue["title"])
        commit = self.mirror.stage(self.work, self.head or self.start, text)
        if not commit:
            return "Nothing changed since the last push."
        self.clean(self.mirror.diff(commit, "--text", limit=200_000_000))
        self.mirror.push(self.branch, commit, self.remote)
        self.remote = self.head = commit
        return f"Pushed {commit[:12]} to {self.branch}."

    def do_pr(self, arg):
        if not self.head:
            raise Failure("push a change first")
        title, _, text = self.clean(arg).partition("\n")
        if not title.strip():
            raise Failure("give a title on the first line and the description below it")
        link = f"For #{self.number}." if self.config.merge else f"Closes #{self.number}."
        text = f"{text.strip()}\n\n{link}".strip()
        self.pull = self.pull or self.github.pull(self.branch, self.mirror.branch)
        if self.pull:
            self.github.edit(self.pull["number"], title.strip()[:200], text)
        else:
            self.pull = self.github.open_pull(self.branch, self.mirror.branch, title.strip()[:200], text)
        self.record["url"] = self.pull["html_url"]
        self.save()
        return self.pull["html_url"]

    def do_prove(self, _):
        if not self.head:
            raise Failure("push a change first")
        verdict, sentence, output = proof.prove(self.mirror, self.head, self.work, self.config)
        self.record["proof"] = {"commit": self.head, "verdict": verdict, "text": sentence}
        self.save()
        return f"{verdict}: {sentence}" + (f"\n\n{output}" if output and verdict != "proven" else "")

    def trusted(self):
        """Whether the tests or a second agent vouch for the pushed commit."""
        if (self.record.get("proof") or {}).get("commit") != self.head:
            self.do_prove("")
        if self.record["proof"]["verdict"] == "proven":
            return True
        if not self.config.review:
            return False
        if (self.record.get("review") or {}).get("commit") != self.head:
            if self.reviews == REVIEWS:
                return False
            self.reviews += 1
            agreed, text = review(self.config, self.mirror, self.issue, self.head)
            self.record["review"] = {"commit": self.head, "agreed": agreed, "text": tail(text, limit=6000)}
            self.save()
        if not self.record["review"]["agreed"]:
            raise Failure("The tests do not show that the change works, and the reviewer does not agree with it:\n"
                          + self.record["review"]["text"])
        return True

    def do_merge(self, _):
        if self.record.get("merged") and not self.head:
            return self.release()
        if not self.head or not self.pull:
            raise Failure("push a change and open a pull request first")
        self.mirror.update()
        self.mirror.vet(self.head)
        head, waiting, failed = self.github.checks(self.pull["number"], self.config.checks)
        if head != self.head:
            raise Failure("the pull request has another commit than the last push; try again in a minute")
        if failed:
            raise Failure(f"these checks failed: {', '.join(failed)}\n\n{self.github.failures(head)}")
        if waiting:
            raise Failure(f"these checks have not passed yet: {', '.join(waiting)}. Wait a minute and try again.")
        trusted = self.trusted()
        if not self.config.merge or not trusted:
            self.wait("The pull request is ready for you to look at and merge.",
                      f"{self.pull['html_url']} is ready to merge.\n\n{self.record['proof']['text']}"
                      + ("\n\nA second agent read the change and agreed." if trusted
                         and self.record["proof"]["verdict"] != "proven" else ""))
            return WAITS
        self.record["merged"] = self.github.merge(self.pull["number"], self.head, self.config.method)
        self.record["released"] = not self.config.after_merge
        self.save()
        self.head, self.pull, self.stale = None, None, True
        try:
            self.github.delete(self.branch)
            self.remote = None
        except Failure:
            self.remote = self.mirror.fetch(self.branch)  # GitHub may have deleted the branch by itself
        return self.release()

    def release(self):
        """Run the command of the owner for a merged commit. Until it succeeds, the issue cannot close."""
        commit = self.record["merged"]
        if not self.record["released"]:
            command = [word.replace("{commit}", commit) for word in self.config.after_merge]
            code, output, errors = self.mirror.host.run(command, seconds=self.config.minutes * 60, limit=50_000_000)
            if code:
                raise Failure(f"Merged as {commit[:12]}, but the command after the merge failed:\n"
                              + tail(output, errors))
            self.record["released"] = True
            self.save()
            return f"Merged as {commit[:12]}, and the command after the merge succeeded:\n{tail(output, limit=2000)}"
        return f"Merged as {commit[:12]}."

    def do_run(self, arg):
        name, _, value = arg.partition(" ")
        value = value.strip()
        command = self.config.commands.get(name)
        if not command:
            raise Failure(f"unknown command; there are: {', '.join(self.config.commands) or 'none'}")
        if value not in (command.allow or [""]):
            raise Failure(f"allowed values: {', '.join(command.allow) or 'none'}")
        code, output, errors = self.mirror.host.run([word.replace("{arg}", value) for word in command.run],
                                                    seconds=command.minutes * 60, limit=50_000_000)
        if code:
            raise Failure(f"exit code {code}\n{tail(output, errors)}")
        return tail(output, errors)

    def do_comment(self, arg):
        if not arg:
            raise Failure("the comment is empty")
        if self.comments == COMMENTS:
            raise Failure("too many comments in one run")
        self.comments += 1
        self.github.comment(self.number, self.clean(arg))
        return "Commented."

    def do_owner(self, arg):
        if not arg or len(arg) > 200 or "\n" in arg:
            raise Failure("say in one sentence of at most 200 characters what the person must do and why")
        self.wait(self.clean(arg), arg)
        return WAITS

    def wait(self, reason, comment):
        self.github.comment(self.number, comment)
        self.github.label(self.number, "needs-owner")
        self.owner = reason

    def do_close(self, arg):
        if not arg:
            raise Failure("say what you checked and what came out")
        if self.record.get("merged") and not self.record["released"]:
            raise Failure("the command after the merge has not succeeded; fix that, then run merge again")
        if self.head:
            raise Failure("the pushed change is not merged; run merge")
        self.github.comment(self.number, self.clean(arg))
        self.github.close(self.number)
        self.done = "merged" if self.record.get("merged") else "closed without a change"
        return "Closed. Stop here."


class Broker:
    """Listen on a socket file in the sandbox and answer one request at a time."""

    def __init__(self, folder, job):
        self.job, self.seen, self.count, self.busy, self.refusals = job, time.monotonic(), 0, False, []
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(str(Path(folder) / "broker"))
        self.server.listen(8)
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while True:
            try:
                client, _ = self.server.accept()
            except OSError:
                return
            with client:
                try:
                    client.settimeout(30)
                    self.handle(client)
                except (OSError, ValueError):
                    pass

    def handle(self, client):
        data = b""
        while not data.endswith(b"\n"):
            part = client.recv(65536)
            if not part or len(data) > 1_000_000:
                return
            data += part
        request = json.loads(data)
        action, arg = str(request["action"]) if "action" in request else "", str(request.get("arg", ""))
        self.count, self.busy = self.count + 1, True
        try:
            ok, text = True, self.job.ask(action, arg)
        except Failure as error:
            ok, text = False, str(error)
        except Exception as error:  # an unexpected fault must not end the broker
            traceback.print_exc(file=sys.stderr)
            ok, text = False, f"internal error: {type(error).__name__}"
        finally:
            self.seen, self.busy = time.monotonic(), False
        print(f"  {action} {'ok' if ok else 'refused'}: {text.splitlines()[0][:200] if text else ''}", flush=True)
        if not ok:
            self.refusals.append(f"{action}: {text[:500]}")
        client.sendall(json.dumps({"ok": ok, "text": text}).encode())

    def close(self):
        """Stop listening and let a request in progress end, for at most a minute."""
        self.server.close()
        deadline = time.monotonic() + 60
        while self.busy and time.monotonic() < deadline:
            time.sleep(0.2)
