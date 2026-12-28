"""The sandbox of the agents, and the filter that is its only way to the network."""
import ipaddress
import os
import shutil
import socket
import threading
import time
from pathlib import Path

from . import inside

HERE = Path(__file__).parent
SYSTEM = ("bin", "sbin", "lib", "lib32", "lib64", "libx32")
ETC = ("alternatives", "ca-certificates", "ca-certificates.conf", "crypto-policies", "ld.so.cache", "ld.so.conf",
       "ld.so.conf.d", "localtime", "pki", "ssl")
PROXY = f"http://127.0.0.1:{inside.PORT}"


class Box:
    """Build bubblewrap commands. A box has no network, no login and no home unless it gets them."""

    def __init__(self, state, mounts=()):
        self.state, self.mounts = Path(state), list(mounts)

    def prepare(self):
        """Write the few files that every box sees."""
        etc, tools = self.state / "etc", self.state / "bin"
        etc.mkdir(parents=True, exist_ok=True)
        tools.mkdir(exist_ok=True)
        user, group = os.getuid(), os.getgid()
        (etc / "passwd").write_text(f"amyrlin:x:{user}:{group}::/tmp:/bin/bash\n")
        (etc / "group").write_text(f"amyrlin:x:{group}:\n")
        (etc / "hosts").write_text("127.0.0.1 localhost\n")
        shutil.copyfile(HERE / "client.py", tools / "amyrlin")
        (tools / "amyrlin").chmod(0o755)

    def path(self):
        found = [folder for mount in map(Path, self.mounts) for folder in (mount / "bin", mount) if folder.is_dir()]
        return ":".join([str(self.state / "bin"), *map(str, found), "/usr/local/bin", "/usr/bin", "/bin"])

    def env(self, home=None, extra=None, network=False):
        """The whole environment of a box. Secrets go here and never on a command line."""
        env = {"PATH": self.path(), "HOME": str(home or "/tmp"), "USER": "amyrlin", "LANG": "C.UTF-8", "TERM": "dumb",
               "GIT_AUTHOR_NAME": "amyrlin", "GIT_AUTHOR_EMAIL": "amyrlin@localhost", "GIT_TERMINAL_PROMPT": "0",
               "GIT_COMMITTER_NAME": "amyrlin", "GIT_COMMITTER_EMAIL": "amyrlin@localhost", "GIT_PAGER": "cat"}
        if network:
            env |= dict.fromkeys(("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"), PROXY)
            env |= dict.fromkeys(("NO_PROXY", "no_proxy"), "localhost,127.0.0.1") | {"NODE_USE_ENV_PROXY": "1"}
        return env | (extra or {})

    def command(self, command, read=(), write=(), run=None, cwd="/tmp"):
        """Read and write are pairs of a folder outside and its place inside. Run is the folder of the sockets."""
        out = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--hostname", "amyrlin",
               "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--ro-bind", "/usr", "/usr"]
        for name in SYSTEM:
            place = Path("/", name)
            if place.is_symlink():
                out += ["--symlink", os.readlink(place), str(place)]
            elif place.is_dir():
                out += ["--ro-bind", str(place), str(place)]
        for name in ETC:
            out += ["--ro-bind-try", f"/etc/{name}", f"/etc/{name}"]
        for name in ("passwd", "group", "hosts"):
            out += ["--ro-bind", str(self.state / "etc" / name), f"/etc/{name}"]
        for folder in (self.state / "bin", *self.mounts):
            out += ["--ro-bind", str(folder), str(folder)]
        for source, target in read:
            out += ["--ro-bind", str(source), str(target)]
        for source, target in write:
            out += ["--bind", str(source), str(target)]
        if run:
            out += ["--ro-bind", str(run), "/run/amyrlin", "--ro-bind", str(HERE / "inside.py"), "/run/inside.py"]
            command = ["/usr/bin/python3", "-I", "/run/inside.py", *command]
        return [*out, "--remount-ro", "/", "--chdir", str(cwd), "--", *command]


def allowed(host, hosts):
    host = host.lower().rstrip(".")
    return any(host == item or item.startswith("*.") and host.endswith(item[1:]) for item in hosts)


def public(host):
    """Connect to a host, but never to an address inside the local network."""
    for *_, address in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM):
        ip = ipaddress.ip_address(address[0].partition("%")[0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not ip.is_global or ip.is_multicast:
            continue
        try:
            return socket.create_connection((str(ip), 443), timeout=20)
        except OSError:
            continue
    return None


class Filter:
    """A proxy on a socket file. It opens HTTPS connections to the listed hosts and nothing else."""

    def __init__(self, folder, hosts):
        self.hosts, self.refused, self.seen = [host.lower() for host in hosts], set(), time.monotonic()
        self.slots = threading.BoundedSemaphore(128)
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(str(Path(folder) / "proxy"))
        self.server.listen(64)
        threading.Thread(target=self.serve, daemon=True).start()

    def touch(self):
        self.seen = time.monotonic()

    def serve(self):
        while True:
            try:
                client, _ = self.server.accept()
            except OSError:
                return
            if self.slots.acquire(blocking=False):
                threading.Thread(target=self.handle, args=(client,), daemon=True).start()
            else:
                client.close()

    def handle(self, client):
        try:
            with client:
                self.connect(client)
        except (OSError, ValueError):
            pass
        finally:
            self.slots.release()

    def connect(self, client):
        client.settimeout(30)
        head = b""
        while b"\r\n\r\n" not in head:
            data = client.recv(4096)
            if not data or len(head) > 16384:
                return
            head += data
        head, _, rest = head.partition(b"\r\n\r\n")
        method, target, *_ = head.split(b"\r\n")[0].decode("latin-1").split(" ") + ["", ""]
        host, _, port = target.rpartition(":")
        if method != "CONNECT" or port != "443" or not allowed(host, self.hosts):
            name = target.split("//")[-1].split("/")[0][:200]
            if len(self.refused) < 50 and name.isprintable():
                self.refused.add(name)
            client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            return
        server = public(host)
        if not server:
            client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            return
        with server:
            client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            client.settimeout(None)
            server.settimeout(None)
            server.sendall(rest)
            self.touch()
            inside.relay(client, server, self.touch)

    def close(self):
        self.server.close()
