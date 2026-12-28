#!/usr/bin/python3 -I
"""amyrlin ACTION [ARG]: ask the broker outside the sandbox for something."""
import json
import socket
import sys

if not 2 <= len(sys.argv) <= 3:
    sys.exit("usage: amyrlin ACTION [ARG], with ARG in quotes")
arg = sys.argv[2] if len(sys.argv) > 2 else ""
if arg == "-":
    arg = sys.stdin.read()
with socket.socket(socket.AF_UNIX) as broker:
    broker.connect("/run/amyrlin/broker")
    broker.sendall(json.dumps({"action": sys.argv[1], "arg": arg}).encode() + b"\n")
    answer = b"".join(iter(lambda: broker.recv(65536), b""))
if not answer:
    sys.exit("the broker gave no answer")
answer = json.loads(answer)
print(answer["text"])
sys.exit(0 if answer["ok"] else 1)
