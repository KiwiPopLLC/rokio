"""Black-box loopback checks for the compiled Rattle echo server."""
import contextlib
import os
import select
import socket
import struct
import subprocess
import sys
from pathlib import Path


def round_trip(client, data):
    client.sendall(data)
    reply = bytearray()
    while len(reply) < len(data):
        part = client.recv(len(data) - len(reply))
        if not part:
            raise AssertionError("early EOF")
        reply.extend(part)
    assert reply == data


def check(process):
    assert select.select([process.stdout], [], [], 5)[0], "startup timed out"
    port = int(process.stdout.readline())
    assert 0 < port < 65536

    def connect():
        return socket.create_connection(("127.0.0.1", port), timeout=3)

    with contextlib.ExitStack() as stack:
        clients = [stack.enter_context(connect()) for _ in range(4)]
        round_trip(clients[0], b"first")
        round_trip(clients[1], bytes(range(256)) * 256)
        round_trip(clients[2], b"third")
        round_trip(clients[3], b"fourth")
        round_trip(clients[0], b"still here")
        clients[1].shutdown(socket.SHUT_WR)
        assert clients[1].recv(1) == b"", "EOF did not close peer"
        clients[2].setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    print("PASS four concurrent clients, multi-buffer binary data, half-close and reset")

    # Stop reading on a connection with a small TCP window. While its
    # writer is blocked, a second worker must still serve a new peer.
    with socket.socket() as slow:
        slow.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 32768)
        slow.settimeout(3)
        slow.connect(("127.0.0.1", port))
        slow.settimeout(0.2)
        block = bytes(range(256)) * 256
        sent = 0
        while sent < 16 * 1024 * 1024:
            try:
                n = slow.send(block[sent % len(block):])
            except TimeoutError:
                break
            assert n > 0
            sent += n
        assert 0 < sent < 16 * 1024 * 1024, "could not induce backpressure"
        with connect() as peer:
            round_trip(peer, b"progress during backpressure")
        slow.settimeout(5)
        slow.shutdown(socket.SHUT_WR)
        received = bytearray()
        while part := slow.recv(65536):
            received.extend(part)
        assert received == (block * (sent // len(block) + 1))[:sent]
    print(f"PASS backpressure with {sent} bytes and independent peer progress")

    descriptors = Path(f"/proc/{process.pid}/fd")
    baseline = len(os.listdir(descriptors))
    for i in range(100):
        with connect() as peer:
            round_trip(peer, bytes([i]) * 257)
            peer.shutdown(socket.SHUT_WR)
            assert peer.recv(1) == b""
    assert len(os.listdir(descriptors)) <= baseline, "descriptor count grew"
    assert process.poll() is None
    print("PASS 100 connections with descriptor reuse")


if __name__ == "__main__":
    with subprocess.Popen(sys.argv[1:], stdout=subprocess.PIPE) as server:
        try:
            check(server)
        finally:
            server.terminate()
            try:
                server.wait(timeout=3)
            except subprocess.TimeoutExpired:
                server.kill()
