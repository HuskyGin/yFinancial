"""Keep the test suite independent of local credentials and external services."""

import ipaddress
import socket

import pytest

from src import config_loader


@pytest.fixture(autouse=True)
def offline_environment(monkeypatch):
    monkeypatch.setattr(config_loader, "load_dotenv", lambda *args, **kwargs: False)
    for name in (
        "VERTEX_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "FRED_API_KEY",
        "DISCORD_WEBHOOK_URL", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
    ):
        monkeypatch.setenv(name, "")

    external_attempts = []

    def check_host(host):
        if host in (None, "", "localhost"):
            return
        try:
            if ipaddress.ip_address(host).is_loopback:
                return
        except ValueError:
            pass
        external_attempts.append(1)
        raise AssertionError("Tests must stub external network access")

    getaddrinfo = socket.getaddrinfo
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex

    def local_lookup(host, *args, **kwargs):
        check_host(host)
        return getaddrinfo(host, *args, **kwargs)

    def local_connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            check_host(address[0])
        return connect(sock, address)

    def local_connect_ex(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            check_host(address[0])
        return connect_ex(sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", local_lookup)
    monkeypatch.setattr(socket.socket, "connect", local_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", local_connect_ex)
    yield
    assert not external_attempts, "A test tried to contact an external service"
