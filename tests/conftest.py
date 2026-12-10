import socket

import pytest


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Only loopback may be connected to in tests."""
    real = socket.socket.connect

    def guard(self, address, *a, **k):
        host = address[0] if isinstance(address, tuple) else address
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise RuntimeError("network access blocked in tests")
        return real(self, address, *a, **k)

    monkeypatch.setattr(socket.socket, "connect", guard)
