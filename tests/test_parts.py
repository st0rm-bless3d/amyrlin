import datetime
import socket
import subprocess as sp
import threading

import pytest

from amyrlin import Failure, config, inside, proof, sandbox
from amyrlin.github import GitHub
from amyrlin.host import Host
from amyrlin.review import verdict, words


def write(tmp_path, text):
    (tmp_path / "a.toml").write_text(text)
    return tmp_path / "a.toml"


GOOD = 'repo = "Owner/thing"\n%s\n[worker]\ncommand = ["agent"]\n%s'


def test_settings(tmp_path):
    found = config.load(write(tmp_path, GOOD % ("", 'hosts = ["*.example.com"]\n[tests]\n".go" = ["go", "test"]\n'
                                                    '[commands.restart]\nrun = ["x", "{arg}"]\nallow = ["web"]')))
    assert found.owners == ["owner"] and not found.merge and found.commands["restart"].allow == ["web"]
    assert found.tests[".go"] == ["go", "test"] and found.tests[".sh"] == ["bash"]


@pytest.mark.parametrize("top, end, text", [
    ("marge = true", "", "unknown setting: marge"), ("runs = 0", "", "above zero"), ("merge = 1", "", "true or false"),
    ("merge = true", "", "checks"), ('hours = "22-7"', "", "hours"), ('mounts = ["~"]', "", "private"),
    ('mounts = ["/"]', "", "private"), ('mounts = ["~/.ssh"]', "", "private|exist"), ('share = ["../x"]', "", "inside"),
    ("", 'hosts = ["https://x.com"]', "host name"), ("", 'hosts = ["*"]', "host name"), ("", "x = 1", "worker.x"),
    ("", '[review]\nhosts = []', "review.command"), ("", '[commands.x]\nrun = ["x", "{arg}"]', "allowed values"),
])
def test_wrong_settings(tmp_path, top, end, text):
    with pytest.raises(Failure, match=text):
        config.load(write(tmp_path, GOOD % (top, end)))


def test_the_example_is_valid(tmp_path):
    config.load("amyrlin.toml")


def test_hours():
    def at(hour):
        return datetime.datetime(2026, 1, 1, hour)
    assert config.open_now("22:00-07:00", at(23)) and config.open_now("22:00-07:00", at(3))
    assert not config.open_now("22:00-07:00", at(7))
    assert config.open_now("09:00-17:00", at(9)) and config.open_now("", at(1))


def test_runner():
    assert proof.runner("tests/conftest.py", config.TESTS) is None is proof.runner("tests/data.txt", config.TESTS)
    assert proof.runner("a/b_test.go", {".go": ["go", "test", "./{dir}"]}) == ["go", "test", "./a"]
    assert proof.runner("x.test.js", config.TESTS) == ["node", "--test", "x.test.js"]
    for name in ("tests/a", "src/a_test.go", "a.spec.ts", "test_x.py", "x/__tests__/a.js", "test-x.sh"):
        assert proof.TEST.search(name)
    assert not proof.TEST.search("src/latest.py") and not proof.TEST.search("contest/a.py")


def test_judge():
    old, both = ({"a"}, True, True), ({"a", "b"}, True, True)
    assert proof.judge(({"a"}, False, False), both)[0] == "proven"
    assert proof.judge(both, both)[0] == "useless"
    assert proof.judge(both, old)[0] == "unproven"
    assert proof.judge((set(), False, False), (set(), False, False))[0] == "unproven"


def test_verdict():
    assert verdict("fine\n**GO**\n\n") is True and verdict("x\nNO_GO") is False
    assert verdict("GO\nbut") is None is verdict("")
    assert words(["a", "{prompt}"], "hi") == (["a", "hi"], b"") and words(["a"], "hi") == (["a"], b"hi")


def test_checks():
    runs = [{"workflowName": "Tests", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"}]

    def ask(*more):
        import json
        github = GitHub("a/b", None)
        github.gh = lambda *_: json.dumps({"headRefOid": "1", "statusCheckRollup": [*runs, *more]})
        return github.checks(1, ["Tests / test"])[1:]
    assert ask() == ([], [])
    assert ask({"workflowName": "Tests", "name": "test", "status": "IN_PROGRESS", "conclusion": ""})[0]
    assert ask({"workflowName": "Tests", "name": "test", "status": "COMPLETED", "conclusion": "FAILURE"})[1]
    runs.clear()
    assert ask({"context": "Tests / test", "state": "SUCCESS"})[0]


def test_host_limits():
    with pytest.raises(Failure, match="more than"):
        Host().run(["yes"], limit=1000)
    with pytest.raises(Failure, match="longer"):
        Host().run(["sleep", "9"], seconds=0.2)
    assert Host().run(["cat"], data=b"x" * 500_000)[1] == b"x" * 500_000


def test_hosts():
    assert sandbox.allowed("API.example.com", ["*.example.com"]) and sandbox.allowed("a.b", ["a.b"])
    assert not sandbox.allowed("example.com", ["*.example.com"])
    assert not sandbox.allowed("evilexample.com", ["*.example.com"])
    assert sandbox.public("localhost") is None


@pytest.fixture
def box(tmp_path):
    found = sandbox.Box(tmp_path / "state")
    found.prepare()
    return found


def test_the_box_sees_little(box, tmp_path):
    (tmp_path / "secret").write_text("x")
    script = f"ls {tmp_path} ~ /home /root 2>/dev/null; touch /x /usr/x 2>/dev/null; ls /sys/class/net 2>/dev/null; env"
    output = Host().run(box.command(["bash", "-c", script]), env=box.env())[1].decode()
    assert "secret" not in output and "GH_TOKEN" not in output and "eth" not in output
    assert Host().run(box.command(["bash", "-c", "exec 3<>/dev/tcp/1.1.1.1/443"]), env=box.env())[0]


def test_the_filter_is_the_only_way_out(box, tmp_path, monkeypatch):
    server = socket.create_server(("127.0.0.1", 0))

    def answer():
        client, _ = server.accept()
        client.sendall(client.recv(100).upper())
        client.close()
    threading.Thread(target=answer, daemon=True).start()
    monkeypatch.setattr(sandbox, "public", lambda host: socket.create_connection(server.getsockname()))
    folder = tmp_path / "s"
    folder.mkdir()
    gate = sandbox.Filter(folder, ["good.example.com"])
    script = """
import socket
for host in ("good.example.com:443", "bad.example.com:443", "good.example.com:80"):
    s = socket.create_connection(("127.0.0.1", 3128))
    s.sendall(f"CONNECT {host} HTTP/1.1\\r\\n\\r\\n".encode())
    print(s.recv(100).split()[1].decode())
    if host == "good.example.com:443":
        s.sendall(b"hello"); print(s.recv(100).decode())
"""
    done = sp.run(box.command(["python3", "-c", script], run=folder), env=box.env(network=True),
                  capture_output=True, text=True)
    assert done.stdout.split() == ["200", "HELLO", "403", "403"], done.stderr
    assert gate.refused == {"bad.example.com:443", "good.example.com:80"}
    assert inside.PORT == 3128
