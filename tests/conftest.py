"""Keep the regression suite offline and able to exit.

Two process-wide behaviours of the application need teardown in a test process:

1. **Network.** The CI step is named "Run offline regression tests with
   pytest", but nothing enforced it. A test that forgets to script a model
   reply opens a real socket to the configured provider host and waits out the
   request timeout, twice, because a transient failure is retried.
2. **Worker threads.** ``DatabaseBroker`` (``gamas_bot.db_broker``) caches one
   ``Database`` per file for the life of the process. Each ``aiosqlite``
   connection owns a **non-daemon** worker thread, so a broker entry that is
   never closed keeps the interpreter alive after the last test: ``unittest``
   prints its summary, then the process hangs in ``threading._shutdown``
   forever. On CI that is the whole job, cancelled at the 20-minute timeout.

The autouse fixture refuses non-loopback resolve/connect; the session-finish
hook closes the broker so the interpreter can always exit.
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


@pytest.fixture(autouse=True)
def _release_shared_broker():
    """Drop the process-wide connection broker after each test.

    ``make_wsgi_app`` requests go through ``get_broker().run(...)``, which opens
    a ``Database`` on a private event loop thread. Nothing in the application
    closes it for a test process, and its ``aiosqlite`` worker thread is
    non-daemon, so leaving it open is enough to hang the interpreter after the
    run. Closing it per test also keeps databases independent between tests.
    """
    yield
    try:
        from gamas_bot.db_broker import reset_broker

        reset_broker()
    except Exception:  # pragma: no cover - teardown must never fail a test
        pass


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001
    """Last-resort close so a leaked broker can never block interpreter exit."""
    try:
        from gamas_bot.db_broker import reset_broker

        reset_broker()
    except Exception:  # pragma: no cover
        pass
