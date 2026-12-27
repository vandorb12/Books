"""Bounded native IPC. No network transport and no fallback to a shell."""
import json
import socket


def exchange(message):
    payload = json.dumps(message).encode() + b"\n"
    if len(payload) > 2048:
        raise ValueError("Request too long")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
        channel.settimeout(8)
        channel.connect("/run/books-operator.sock")
        channel.sendall(payload)
        with channel.makefile("rb") as reader:
            line = reader.readline(65537)
    if not line.endswith(b"\n") or len(line) > 65536:
        raise ValueError("Incomplete operator response")
    result = json.loads(line)
    if not isinstance(result, dict) or "error" in result:
        raise ValueError("Network decision unavailable. Refresh the page or use the console.")
    return result
