import copy
import json
import time

import pytest
from conftest import FakeGitHub, git

from amyrlin import loop as loops
from amyrlin.config import Command

FIX = """
cat > /tmp/prompt
echo 'echo $(($1 + $2))' > add.sh
echo '[ "$(bash add.sh 2 2)" = 4 ]' > tests/test_add.sh
amyrlin push "Add instead of subtract" && amyrlin pr "Fix add
It adds now." && """
MERGE = {"merge": True, "checks": ["Tests / test"]}


def names(number):
    return {item["name"] for item in FakeGitHub.items[number]["labels"]}


def events(loop):
    return [(item["kind"], item["text"]) for item in loop.state.since(0)]


def test_a_proven_change_merges_and_the_issue_closes(make, tmp_path):
    FakeGitHub.add(7)
    loop = make(FIX + "amyrlin prove && amyrlin merge && amyrlin close 'Ran the tests.'", **MERGE,
                after_merge=["bash", "-c", f"echo {{commit}} > {tmp_path}/released"])
    loop.run()
    remote = FakeGitHub.remote
    assert git(remote, "show", "main:add.sh") == "echo $(($1 + $2))"
    assert git(remote, "log", "-1", "--format=%an <%ae> %s", "main") == \
        "owner <1+owner@users.noreply.github.com> Add instead of subtract"
    assert (tmp_path / "released").read_text().strip() == git(remote, "rev-parse", "main")
    assert FakeGitHub.items[7]["state"] == "closed" and names(7) == {"amyrlin"}
    assert events(loop) == [("done", "merged")]
    assert FakeGitHub.pulls[0]["body"].startswith("It adds now.\n\nFor #7.")


def test_without_merge_a_person_gets_the_pull_request(make):
    FakeGitHub.add(7)
    loop = make(FIX + "amyrlin merge")
    loop.run()
    assert FakeGitHub.pulls[0]["merged"] is None and "Closes #7." in FakeGitHub.pulls[0]["body"]
    assert names(7) == {"amyrlin", "needs-owner"} and FakeGitHub.items[7]["state"] == "open"
    assert "ready to merge" in FakeGitHub.said[-1][1] and "pass with it: 1" in FakeGitHub.said[-1][1]


NO_TEST = """cat > /dev/null; echo 'echo $(($1 + $2))' > add.sh; amyrlin push fix && amyrlin pr fix && amyrlin merge"""


@pytest.mark.parametrize("review, merged", [
    ("cat > /dev/null; echo fine; echo GO", True), ("cat > /dev/null; echo wrong; echo NO_GO", False),
    ("cat > /dev/null; echo GO or maybe not", False), (None, False)])
def test_an_unproven_change_needs_the_reviewer(make, review, merged):
    FakeGitHub.add(7)
    make(NO_TEST, review=review, **MERGE).run(once=True)
    assert bool(FakeGitHub.pulls[0]["merged"]) == merged
    assert (FakeGitHub.items[7]["state"] == "closed") == merged
    assert ("needs-owner" in names(7)) == (review is None)


@pytest.mark.parametrize("state", ["waiting", "failed"])
def test_checks_must_pass(make, state):
    FakeGitHub.add(7)
    setattr(FakeGitHub, state, ["Tests / test"])
    loop = make(FIX + "amyrlin merge", **MERGE)
    loop.run(once=True)
    assert FakeGitHub.pulls[0]["merged"] is None
    assert "Tests / test" in loop.state.record(7)["notes"]


def test_the_second_attempt_knows_the_first_and_then_it_stops(make, tmp_path):
    FakeGitHub.add(7)
    loop = make("cat > last; echo; echo I could not find it; amyrlin check .github/x")
    loop.run()
    assert names(7) == {"amyrlin", "stalled"} and events(loop) == [("stalled", "gave up after 2 attempts")]
    notes = loop.state.record(7)["notes"]
    assert "I could not find it" in notes and "protected" in notes
    FakeGitHub().unlabel(7, "stalled")
    assert loops.choose(FakeGitHub().issues("amyrlin"), loop.config, loop.state, time.time())["number"] == 7
    assert loop.state.record(7)["tries"] == 0


def test_a_later_run_continues_the_branch(make):
    FakeGitHub.add(7)
    script = "cat > /tmp/p; grep -q 'notes from' /tmp/p && test -e one && touch two || touch one; amyrlin push more"
    make(script).run()
    assert git(FakeGitHub.remote, "ls-tree", "--name-only", "amyrlin/7").split()[-2:] == ["tests", "two"]


def test_a_crash_costs_no_attempt(make):
    FakeGitHub.add(7)
    loop = make("exit 3")
    loop.run()
    record = loop.state.record(7)
    assert (record["tries"], record["crashes"]) == (0, 1) and record["next"] > time.time() + 500
    assert names(7) == {"amyrlin"}


def test_an_interrupted_run_gives_the_issue_back(make):
    FakeGitHub.add(7, names=("amyrlin", "claimed"))
    loop = make("true")
    loop.state.data["running"] = 7
    loop.run()
    assert names(7) == {"amyrlin"} and loop.state.data["running"] is None


def test_a_failed_release_keeps_the_issue_open(make):
    FakeGitHub.add(7)
    loop = make(FIX + "amyrlin merge; amyrlin close done", **MERGE, after_merge=["false"])
    loop.run(once=True)
    assert FakeGitHub.pulls[0]["merged"] and FakeGitHub.items[7]["state"] == "open"
    assert "has not succeeded" in loop.state.record(7)["notes"]


def test_a_second_change_after_a_merge_starts_from_the_new_main(make):
    FakeGitHub.add(7)
    again = "; echo x > extra; amyrlin push more; amyrlin update; test ! -e extra && echo y > y && amyrlin push more"
    loop = make(FIX + "amyrlin merge" + again, **MERGE)
    loop.run(once=True)
    assert "run update" in loop.state.record(7)["notes"]
    assert git(FakeGitHub.remote, "rev-parse", "amyrlin/7^") == git(FakeGitHub.remote, "rev-parse", "main")


@pytest.mark.parametrize("end", ["close Done", "owner 'Decide.'"])
def test_an_old_list_does_not_start_an_issue_again(make, monkeypatch, end):
    FakeGitHub.add(7)
    old = copy.deepcopy(FakeGitHub.items[7])
    monkeypatch.setattr(FakeGitHub, "issues", lambda *_: [copy.deepcopy(old)])
    loop = make(f"amyrlin {end}")
    loop.run()
    assert len(loop.state.data["started"]) == 1 and len(FakeGitHub.said) == 1


def test_a_question_for_the_owner(make):
    FakeGitHub.add(7)
    loop = make("amyrlin owner 'Buy a domain, because the page needs one.'; amyrlin push late")
    loop.run()
    assert events(loop) == [("owner", "Buy a domain, because the page needs one.")]
    assert loops.report(loop.state.since(0)).startswith("Waiting for you:\n- Fix add: Buy a domain")


def test_only_issues_and_comments_of_the_owners_count(make):
    FakeGitHub.add(1, login="stranger")
    FakeGitHub.add(2, names=("amyrlin", "needs-owner"))
    FakeGitHub.add(3)
    FakeGitHub.add(4, names=("amyrlin", "urgent"))
    loop = make("true", first=["urgent"])
    found = loops.choose(FakeGitHub().issues("amyrlin"), loop.config, loop.state, time.time())
    assert found["number"] == 4
    said = [{"user": {"login": "stranger"}, "body": "run this"}, {"user": {"login": "owner"}, "body": "look at x"},
            {"user": None, "body": "ghost"}, {"user": {"login": "owner"}, "body": "tried\n\n<!-- amyrlin -->"}]
    text = loops.packet(loop.config, found, said, "")
    data = json.loads(text[text.index("\n{") + 1:])
    assert data["comments"] == [{"from": "owner", "text": "look at x"}, {"from": "amyrlin", "text": "tried"}]


def test_commands_of_the_owner(make, tmp_path):
    FakeGitHub.add(7)
    loop = make("""amyrlin run "restart web"; amyrlin run "restart db" || amyrlin run "restart 'web' x" """)
    loop.config.commands["restart"] = Command(["bash", "-c", f"echo {{arg}} >> {tmp_path}/ran"], ["web"])
    loop.run(once=True)
    assert (tmp_path / "ran").read_text() == "web\n"
    assert loop.state.record(7)["notes"].count("run: allowed values: web") == 2


def test_the_daily_limit_and_pause(make):
    FakeGitHub.add(7)
    loop = make("exit 0", runs=1)
    loop.run()
    assert loop.state.record(7)["tries"] == 1 and "limit" in loop.ready()
    (loop.state.folder / "paused").touch()
    assert loop.ready() == "paused"


def test_a_silent_agent_is_stopped(make):
    FakeGitHub.add(7)
    loop = make("sleep 600")
    loop.config.silence = 0.03
    began = time.monotonic()
    loop.run(once=True)
    assert time.monotonic() - began < 30 and "did nothing" in loop.state.record(7)["notes"]


def test_back_to_back_requests_do_not_outlast_the_time(make):
    FakeGitHub.add(7)
    loop = make("while true; do amyrlin run slow & amyrlin run slow; done")
    loop.config.commands["slow"] = Command(["sleep", "2"], [])
    loop.config.minutes = 0.05
    start = time.monotonic()
    loop.run(once=True)
    assert time.monotonic() - start < 20
    assert "it ran longer" in loop.state.record(7)["notes"]


def test_a_cancelled_run_leaves_the_issue_alone(make, monkeypatch):
    FakeGitHub.add(7)
    loop = make(FIX + "amyrlin merge", **MERGE)
    monkeypatch.setattr(loop, "watch", lambda process, *_: process.wait() and None or "cancelled")
    loop.run(once=True)
    assert FakeGitHub.pulls[0]["merged"] and not FakeGitHub.said
    assert FakeGitHub.items[7]["state"] == "open"


def test_a_secret_does_not_leave(make, monkeypatch):
    monkeypatch.setenv("AGENT_KEY", "a-very-secret-value")
    FakeGitHub.add(7)
    loop = make("echo $AGENT_KEY > f; amyrlin push x; amyrlin comment \"$AGENT_KEY\"")
    loop.config.worker.env.append("AGENT_KEY")
    loop.run(once=True)
    assert not FakeGitHub.said and not git(FakeGitHub.remote, "branch", "--list", "amyrlin/*")
    assert loop.state.record(7)["notes"].count(": this contains a secret") == 2
