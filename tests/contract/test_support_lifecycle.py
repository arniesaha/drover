"""Lifecycle contracts for the HTTP doubles used by harnessd tests."""

from __future__ import annotations

import socket
import threading
import time
from http.server import BaseHTTPRequestHandler

import pytest

from .support import _start_fixture_server, _stop_fixture_server, _write_response


def test_fixture_server_waits_for_an_inflight_request_before_shutdown():
    entered = threading.Event()
    release = threading.Event()
    responded = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers["Content-Length"]))
            entered.set()
            assert release.wait(timeout=5)
            data = b"{}"
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            assert _write_response(self, data)
            responded.set()

        def log_message(self, *_args):
            pass

    server, server_thread = _start_fixture_server(Handler)
    client = socket.create_connection(("127.0.0.1", server.server_port), timeout=5)
    client.sendall(b"POST / HTTP/1.1\r\nHost: fixture\r\nContent-Length: 2\r\n\r\n{}")
    assert entered.wait(timeout=5)

    stopped = threading.Event()

    def stop_server():
        _stop_fixture_server(server, server_thread)
        stopped.set()

    stopper = threading.Thread(target=stop_server)
    stopper.start()
    try:
        time.sleep(0.05)
        assert stopper.is_alive(), "server shutdown must wait for its request thread"
        release.set()
        stopper.join(timeout=5)
        assert stopped.is_set()
        assert responded.is_set()
        assert b"200" in client.recv(1024)
    finally:
        release.set()
        stopper.join(timeout=5)
        client.close()


@pytest.mark.parametrize("error", [BrokenPipeError(), ConnectionResetError()])
def test_fixture_response_ignores_only_disconnected_clients(error):
    class Writer:
        def write(self, _data):
            raise error

    class Handler:
        wfile = Writer()

    assert _write_response(Handler(), b"fixture") is False


def test_fixture_response_does_not_hide_unexpected_errors():
    class Writer:
        def write(self, _data):
            raise RuntimeError("unexpected fixture failure")

    class Handler:
        wfile = Writer()

    with pytest.raises(RuntimeError, match="unexpected fixture failure"):
        _write_response(Handler(), b"fixture")
