"""Keep the regression suite offline.

The CI step is named "Run offline regression tests with pytest", but nothing
enforced it. A test that forgets to script a model reply does not fail fast: it
opens a real socket to the configured provider host and waits out the request
timeout (twice, because a transient failure is retried). Without egress that
looks like an ordinary failure; on a runner with open egress the same leak
turns the whole suite into a 20-minute hang that the job timeout kills. That is
exactly how run 46402094408 died: step 11 was cancelled at the 20-minute mark
while every local run finishes in under five.

The guard below turns the leak into an immediate, named failure: any attempt to
resolve or connect to a non-loopback host raises with the offending address, so
the missing fake is obvious in seconds.
"""

from __future__ import annotations

import socket

import pytest

_LOOPBACK = {"127.0.0.1", "::1", "localhost", "0.0.0.0", "::", ""}


def _host_of(address: object) -> str:
    """Best-effort host extraction from the shapes ``socket`` accepts."""
    if isinstance(address, (tuple, list)) and address:
        host = address[0]
    else:
        host = address
    if isinstance(host, bytes):
        return host.decode("ascii", "replace")
    if isinstance(host, str):
        return host
    return ""


def _is_loopback(address: object) -> bool:
    host = _host_of(address)
    return host in _LOOPBACK or host.startswith("127.")


def _refuse(kind: str, address: object) -> RuntimeError:
    return RuntimeError(
        f"offline test suite: {kind} to {address!r} was refused. Script the "
        "collaborator (provider session, HTTP fake) instead of reaching the "
        "network; the CI job runs with no egress guarantee and would hang."
    )


@pytest.fixture(autouse=True)
def _offline_suite(monkeypatch: pytest.MonkeyPatch):
    """Refuse every non-loopback resolve/connect for the duration of a test."""
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_create_connection = socket.create_connection
    real_getaddrinfo = socket.getaddrinfo

    def guarded_connect(self, address):  # type: ignore[no-untyped-def]
        if not _is_loopback(address):
            raise _refuse("connection", address)
        return real_connect(self, address)

    def guarded_connect_ex(self, address):  # type: ignore[no-untyped-def]
        if not _is_loopback(address):
            raise _refuse("connection", address)
        return real_connect_ex(self, address)

    def guarded_create_connection(address, *args, **kwargs):  # type: ignore[no-untyped-def]
        if not _is_loopback(address):
            raise _refuse("connection", address)
        return real_create_connection(address, *args, **kwargs)

    def guarded_getaddrinfo(host, *args, **kwargs):  # type: ignore[no-untyped-def]
        if host is not None and not _is_loopback(host):
            raise _refuse("DNS lookup", host)
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    yield
