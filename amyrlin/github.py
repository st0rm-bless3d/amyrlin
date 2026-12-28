"""GitHub through the gh command, which holds the login. Sandboxes never see it."""
import json
from urllib.parse import quote

from . import Failure
from .host import tail

MARK = "<!-- amyrlin -->"
LABELS = {"claimed": ("1d76db", "Amyrlin works on this now"),
          "needs-owner": ("d93f0b", "Waits for a person; remove the label to hand it back"),
          "stalled": ("b60205", "Amyrlin gave up; remove the label to try again")}


class GitHub:
    def __init__(self, repo, host):
        self.repo, self.host = repo, host

    def gh(self, *args, data=None):
        code, output, errors = self.host.run(["gh", *args], data=data, seconds=120, limit=50_000_000)
        if code:
            raise Failure(f"GitHub: {tail(errors, limit=1000) or 'the request failed'}")
        return output.decode(errors="replace")

    def api(self, path, method="GET", body=None, pages=False):
        place = path if path == "user" else f"repos/{self.repo}{path and '/' + path}"
        args = ["api", "-X", method, place]
        if pages:
            args += ["--paginate", "--slurp"]
        text = self.gh(*args, *(["--input", "-"] if body is not None else []),
                       data=None if body is None else json.dumps(body).encode())
        data = json.loads(text) if text.strip() else None
        return [item for page in data for item in page] if pages else data

    def issues(self, label):
        items = self.api(f"issues?state=open&labels={quote(label, safe='')}&per_page=100", pages=True)
        return [item for item in items if "pull_request" not in item]

    def issue(self, number):
        return self.api(f"issues/{number}")

    def comments(self, number, pull=False):
        """All comments, oldest first. A pull request also has reviews and comments on lines."""
        places = [f"issues/{number}/comments"]
        if pull:
            places += [f"pulls/{number}/comments", f"pulls/{number}/reviews"]
        found = [item for place in places for item in self.api(f"{place}?per_page=100", pages=True) if item.get("body")]
        return sorted(found, key=lambda item: item.get("created_at") or item.get("submitted_at") or "")

    def comment(self, number, text):
        self.api(f"issues/{number}/comments", "POST", {"body": f"{text}\n\n{MARK}"})

    def label(self, number, name):
        self.api(f"issues/{number}/labels", "POST", {"labels": [name]})

    def unlabel(self, number, name):
        if name in labels(self.issue(number)):
            self.api(f"issues/{number}/labels/{quote(name, safe='')}", "DELETE")

    def close(self, number):
        self.api(f"issues/{number}", "PATCH", {"state": "closed", "state_reason": "completed"})

    def pull(self, branch, base):
        """The open pull request of a branch, or None."""
        owner = self.repo.split("/")[0]
        found = self.api(f"pulls?state=open&head={owner}:{branch}&base={base}")
        return found[0] if found else None

    def merged(self, branch):
        """The last commits of the merged pull requests of a branch."""
        owner = self.repo.split("/")[0]
        return {item["head"]["sha"] for item in self.api(f"pulls?state=closed&head={owner}:{branch}&per_page=100")
                if item["merged_at"]}

    def open_pull(self, branch, base, title, text):
        return self.api("pulls", "POST", {"head": branch, "base": base, "title": title, "body": f"{text}\n\n{MARK}"})

    def edit(self, number, title, text):
        self.api(f"pulls/{number}", "PATCH", {"title": title, "body": f"{text}\n\n{MARK}"})

    def checks(self, pull, names):
        """The head commit that GitHub knows, the required checks that wait and those that failed."""
        data = json.loads(self.gh("pr", "view", str(pull), "-R", self.repo, "--json", "headRefOid,statusCheckRollup"))
        waiting, failed = [], []
        for name in names:
            runs = [item for item in data["statusCheckRollup"] or [] if name == title(item)]
            if any(item.get("status", "COMPLETED") == "COMPLETED" and result(item) not in ("SUCCESS", "PENDING", "")
                   for item in runs):
                failed.append(name)
            elif not runs or any(result(item) != "SUCCESS" for item in runs):
                waiting.append(name)
        return data["headRefOid"], waiting, failed

    def failures(self, head):
        """The end of the log of every workflow that failed for a commit."""
        runs = self.api(f"actions/runs?head_sha={head}&per_page=50")["workflow_runs"]
        texts = []
        for run in [item for item in runs if item["conclusion"] in ("failure", "timed_out")][:3]:
            code, output, errors = self.host.run(["gh", "run", "view", str(run["id"]), "-R", self.repo, "--log-failed"],
                                                 seconds=120, limit=50_000_000)
            texts.append(f"{run['name']}:\n{tail(errors if code else output, limit=5000)}")
        return "\n\n".join(texts)

    def merge(self, pull, head, method):
        """Merge exactly this commit. GitHub refuses when the branch has moved."""
        return self.api(f"pulls/{pull}/merge", "PUT", {"sha": head, "merge_method": method})["sha"]

    def delete(self, branch):
        self.api(f"git/refs/heads/{branch}", "DELETE")


def title(item):
    """The name of a check as "workflow / job". A bare status must not pass for a job of a workflow."""
    if "context" in item:
        return item["context"].replace(" / ", "/")
    return f"{item['workflowName']} / {item['name']}" if item.get("workflowName") else item["name"]


def result(item):
    return item.get("conclusion") or item.get("state") or ""


def labels(issue):
    return {item["name"] for item in issue["labels"]}
