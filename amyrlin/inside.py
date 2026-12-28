"""The first program in a sandbox: pass 127.0.0.1:3128 to the filter outside, then become the agent.

It runs with the system Python and imports nothing else from this package."""
import os
import socket
import sys
import threading

PORT = 3128
FILTER = "/run/amyrlin/proxy"


def copy(source, target, seen):
    try:
        while data := source.recv(65536):
            seen()
            target.sendall(data)
    except OSError:
        pass
    for end, how in ((target, socket.SHUT_WR), (source, socket.SHUT_RD)):
        try:
            end.shutdown(how)
        except OSError:
            pass


def relay(one, two, seen=lambda: None):
    """Copy both ways until both sides are finished."""
    back = threading.Thread(target=copy, args=(two, one, seen), daemon=True)
    back.start()
    copy(one, two, seen)
    back.join()


def forward(client):
    with client, socket.socket(socket.AF_UNIX) as out:
        try:
            out.connect(FILTER)
        except OSError:
            return
        relay(client, out)


def serve(server):
    while True:
        client, _ = server.accept()
        threading.Thread(target=forward, args=(client,), daemon=True).start()


def main(command):
    server = socket.create_server(("127.0.0.1", PORT), backlog=64)
    child = os.fork()
    if child == 0:
        # The second fork hands the forwarder to init, so the agent has no child that it does not know.
        if os.fork() == 0:
            null = os.open(os.devnull, os.O_RDWR)
            for number in range(3):
                os.dup2(null, number)
            serve(server)
        os._exit(0)
    os.waitpid(child, 0)
    server.close()
    try:
        os.execvp(command[0], command)
    except OSError as error:
        sys.exit(f"{command[0]}: {error.strerror}")


if __name__ == "__main__":
    main(sys.argv[1:])
