"""Connection-time egress guard for provider calls (LITELLM_BLOCK_PRIVATE_EGRESS)."""

import asyncio
import http.server
import socket
import threading
from collections.abc import Iterator

import httpcore
import httpx
import pytest

import litellm
from litellm.llms.custom_httpx import egress_guard
from litellm.llms.custom_httpx.egress_guard import (
    GuardedAsyncNetworkBackend,
    GuardedSyncNetworkBackend,
    PrivateEgressBlockedError,
    guarded_tcp_connector_class,
    is_private_egress_address,
    permitted_addresses,
)
from litellm.llms.custom_httpx.http_handler import (
    AsyncHTTPHandler,
    HTTPHandler,
    _get_httpx_client,
    get_async_httpx_client,
)
from litellm.types.llms.custom_http import httpxSpecialProvider

PUBLIC_IP = "93.184.216.34"

_real_getaddrinfo = socket.getaddrinfo


class _Hits:
    def __init__(self) -> None:
        self.paths: list[str] = []


@pytest.fixture
def local_server() -> Iterator[tuple[int, _Hits]]:
    """An HTTP server on 127.0.0.1 standing in for an internal service."""
    hits = _Hits()

    class Handler(http.server.BaseHTTPRequestHandler):
        def _answer(self) -> None:
            hits.paths.append(self.path)
            if self.path.startswith("/redirect-to-loopback"):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/internal")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = _answer
        do_POST = _answer

        def log_message(self, *args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], hits
    finally:
        server.shutdown()
        server.server_close()


class _Resolver:
    """Fake DNS: maps test host names to answers, in order (for rebinding)."""

    def __init__(self) -> None:
        self.answers: dict[str, list[str]] = {}
        self.calls: list[str] = []

    def set(self, host: str, *answers: str) -> None:
        self.answers[host] = list(answers)

    def __call__(self, host, port, family=0, type=0, proto=0, flags=0):
        name = host.decode() if isinstance(host, bytes) else host
        if name not in self.answers:
            return _real_getaddrinfo(host, port, family, type, proto, flags)
        self.calls.append(name)
        queue = self.answers[name]
        address = queue.pop(0) if len(queue) > 1 else queue[0]
        fam = socket.AF_INET6 if ":" in address else socket.AF_INET
        sockaddr = (address, int(port), 0, 0) if fam == socket.AF_INET6 else (address, int(port))
        return [(fam, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)]


@pytest.fixture
def resolver(monkeypatch: pytest.MonkeyPatch) -> _Resolver:
    fake = _Resolver()
    monkeypatch.setattr(socket, "getaddrinfo", fake)
    return fake


@pytest.fixture
def egress_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LITELLM_BLOCK_PRIVATE_EGRESS", "true")
    monkeypatch.delenv("LITELLM_PRIVATE_EGRESS_ALLOWLIST", raising=False)
    monkeypatch.setattr(litellm, "force_ipv4", False)
    cache = getattr(litellm, "in_memory_llm_clients_cache", None)
    if cache is not None:
        cache.flush_cache()
    yield
    if cache is not None:
        cache.flush_cache()


# ---------------------------------------------------------------------------
# Policy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "127.53.0.9",
        "10.1.2.3",
        "172.16.0.1",
        "172.31.255.254",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "100.127.255.254",
        "0.0.0.0",
        "224.0.0.1",
        "255.255.255.255",
        "::1",
        "::",
        "fe80::1",
        "fe80::1%eth0",
        "fd00:ec2::254",
        "fc00::1",
        "ff02::1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
        "::ffff:10.0.0.1",
        "64:ff9b::7f00:1",
        "64:ff9b::a9fe:a9fe",
        "2002:7f00:1::",
    ],
)
def test_non_public_addresses_are_refused(address: str) -> None:
    assert is_private_egress_address(address) is True


@pytest.mark.parametrize("address", ["8.8.8.8", PUBLIC_IP, "2606:4700::1111", "::ffff:8.8.8.8", "64:ff9b::808:808"])
def test_public_addresses_are_allowed(address: str) -> None:
    assert is_private_egress_address(address) is False


def test_permitted_addresses_drops_internal_answers_and_refuses_when_none_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LITELLM_PRIVATE_EGRESS_ALLOWLIST", raising=False)
    assert permitted_addresses("mixed.test", [PUBLIC_IP, "127.0.0.1"]) == [PUBLIC_IP]
    with pytest.raises(PrivateEgressBlockedError, match="internal.test"):
        permitted_addresses("internal.test", ["10.0.0.5", "::1"])


def test_allowlist_accepts_cidrs_exact_hosts_and_suffixes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "LITELLM_PRIVATE_EGRESS_ALLOWLIST",
        " 10.20.0.0/16, 192.168.7.7 ,ollama.internal, .svc.cluster.local,*.corp.example, fd00::/8",
    )
    assert permitted_addresses("anything.test", ["10.20.3.4"]) == ["10.20.3.4"]
    assert permitted_addresses("anything.test", ["::ffff:10.20.3.4"]) == ["::ffff:10.20.3.4"]
    assert permitted_addresses("anything.test", ["192.168.7.7"]) == ["192.168.7.7"]
    assert permitted_addresses("anything.test", ["fd12::1"]) == ["fd12::1"]
    assert permitted_addresses("OLLAMA.internal.", ["127.0.0.1"]) == ["127.0.0.1"]
    assert permitted_addresses("vllm.ml.svc.cluster.local", ["10.9.9.9"]) == ["10.9.9.9"]
    assert permitted_addresses("a.corp.example", ["10.9.9.9"]) == ["10.9.9.9"]
    for host, address in [
        ("anything.test", "10.21.0.1"),
        ("ollama.internal.evil.test", "127.0.0.1"),
        ("svc.cluster.local.evil.test", "10.9.9.9"),
        ("anything.test", "169.254.169.254"),
    ]:
        with pytest.raises(PrivateEgressBlockedError):
            permitted_addresses(host, [address])


def test_blocking_is_off_unless_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LITELLM_BLOCK_PRIVATE_EGRESS", raising=False)
    assert egress_guard.private_egress_blocking_enabled() is False
    for value in ("true", "True", "1", "yes", "on"):
        monkeypatch.setenv("LITELLM_BLOCK_PRIVATE_EGRESS", value)
        assert egress_guard.private_egress_blocking_enabled() is True
    monkeypatch.setenv("LITELLM_BLOCK_PRIVATE_EGRESS", "false")
    assert egress_guard.private_egress_blocking_enabled() is False


# ---------------------------------------------------------------------------
# httpcore backends: resolve, check, connect to the checked address
# ---------------------------------------------------------------------------


class _RecordingSyncBackend(httpcore.NetworkBackend):
    def __init__(self) -> None:
        self.connected: list[tuple[str, int]] = []

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.connected.append((host, port))
        raise httpcore.ConnectError("recorded")


def test_sync_backend_connects_to_the_public_address_it_checked(resolver: _Resolver, monkeypatch) -> None:
    monkeypatch.delenv("LITELLM_PRIVATE_EGRESS_ALLOWLIST", raising=False)
    resolver.set("api.provider.test", PUBLIC_IP)
    inner = _RecordingSyncBackend()
    with pytest.raises(httpcore.ConnectError, match="recorded"):
        GuardedSyncNetworkBackend(inner).connect_tcp("api.provider.test", 443)
    assert inner.connected == [(PUBLIC_IP, 443)]


def test_sync_backend_refuses_a_host_resolving_to_loopback_before_connecting(resolver: _Resolver, monkeypatch) -> None:
    monkeypatch.delenv("LITELLM_PRIVATE_EGRESS_ALLOWLIST", raising=False)
    resolver.set("rebind.test", "127.0.0.1")
    inner = _RecordingSyncBackend()
    with pytest.raises(PrivateEgressBlockedError):
        GuardedSyncNetworkBackend(inner).connect_tcp("rebind.test", 443)
    assert inner.connected == []


class _RecordingAsyncBackend(httpcore.AsyncNetworkBackend):
    def __init__(self) -> None:
        self.connected: list[tuple[str, int]] = []

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.connected.append((host, port))
        raise httpcore.ConnectError("recorded")


@pytest.mark.asyncio
async def test_async_backend_checks_after_resolution(resolver: _Resolver, monkeypatch) -> None:
    monkeypatch.delenv("LITELLM_PRIVATE_EGRESS_ALLOWLIST", raising=False)
    resolver.set("api.provider.test", PUBLIC_IP)
    resolver.set("rebind.test", "169.254.169.254")
    inner = _RecordingAsyncBackend()
    backend = GuardedAsyncNetworkBackend(inner)
    with pytest.raises(httpcore.ConnectError, match="recorded"):
        await backend.connect_tcp("api.provider.test", 443)
    with pytest.raises(PrivateEgressBlockedError):
        await backend.connect_tcp("rebind.test", 443)
    assert inner.connected == [(PUBLIC_IP, 443)]


# ---------------------------------------------------------------------------
# End to end through the handlers LiteLLM uses for provider calls
# ---------------------------------------------------------------------------


def test_sync_provider_client_blocks_dns_rebinding_to_loopback(local_server, resolver, egress_on) -> None:
    port, hits = local_server
    # A validator resolving the api_base first sees a public address; the
    # name then rebinds to loopback by the time the provider call connects.
    resolver.set("rebind.test", PUBLIC_IP, "127.0.0.1")
    assert socket.getaddrinfo("rebind.test", port)[0][4][0] == PUBLIC_IP

    client = HTTPHandler(block_private_egress=True)
    with pytest.raises(httpx.ConnectError, match="Blocked provider connection"):
        client.post(f"http://rebind.test:{port}/v1/chat/completions", json={})
    assert hits.paths == []


def test_sync_provider_client_blocks_ip_literals_and_redirects_to_internal(
    local_server, resolver, egress_on, monkeypatch
) -> None:
    port, hits = local_server
    client = HTTPHandler(block_private_egress=True)
    with pytest.raises(httpx.ConnectError):
        client.get(f"http://127.0.0.1:{port}/internal")
    assert hits.paths == []

    # The first hop is allowlisted by name; the redirect it answers with
    # points at loopback and is refused at connection time.
    monkeypatch.setenv("LITELLM_PRIVATE_EGRESS_ALLOWLIST", "allowed.test")
    resolver.set("allowed.test", "127.0.0.1")
    with pytest.raises(httpx.ConnectError):
        client.get(f"http://allowed.test:{port}/redirect-to-loopback", follow_redirects=True)
    assert hits.paths == ["/redirect-to-loopback"]


def test_allowlisted_internal_host_is_reachable(local_server, resolver, egress_on, monkeypatch) -> None:
    port, hits = local_server
    monkeypatch.setenv("LITELLM_PRIVATE_EGRESS_ALLOWLIST", "ollama.internal")
    resolver.set("ollama.internal", "127.0.0.1")
    response = HTTPHandler(block_private_egress=True).post(f"http://ollama.internal:{port}/api/chat", json={})
    assert response.status_code == 200
    assert hits.paths == ["/api/chat"]


def test_guard_is_inert_when_not_enabled(local_server, resolver, monkeypatch) -> None:
    port, hits = local_server
    monkeypatch.delenv("LITELLM_BLOCK_PRIVATE_EGRESS", raising=False)
    resolver.set("rebind.test", "127.0.0.1")
    response = HTTPHandler(block_private_egress=True).get(f"http://rebind.test:{port}/x")
    assert response.status_code == 200
    assert hits.paths == ["/x"]


@pytest.mark.asyncio
@pytest.mark.parametrize("use_aiohttp", [True, False], ids=["aiohttp", "httpx"])
async def test_async_provider_client_blocks_rebinding_and_passes_allowlisted(
    local_server, resolver, egress_on, monkeypatch, use_aiohttp: bool
) -> None:
    port, hits = local_server
    monkeypatch.setattr(litellm, "disable_aiohttp_transport", not use_aiohttp)
    monkeypatch.setenv("DISABLE_AIOHTTP_TRANSPORT", "False" if use_aiohttp else "True")
    resolver.set("rebind.test", PUBLIC_IP, "127.0.0.1")
    assert socket.getaddrinfo("rebind.test", port)[0][4][0] == PUBLIC_IP

    from litellm.llms.custom_httpx.aiohttp_transport import LiteLLMAiohttpTransport

    handler = AsyncHTTPHandler(block_private_egress=True)
    assert isinstance(handler.client._transport, LiteLLMAiohttpTransport) is use_aiohttp
    try:
        with pytest.raises(httpx.ConnectError):
            await handler.post(f"http://rebind.test:{port}/v1/chat/completions", json={})
        with pytest.raises(httpx.ConnectError):
            await handler.get(f"http://[::ffff:127.0.0.1]:{port}/x")
        with pytest.raises(httpx.ConnectError):
            await handler.get(f"http://127.0.0.1:{port}/x")
        assert hits.paths == []

        monkeypatch.setenv("LITELLM_PRIVATE_EGRESS_ALLOWLIST", "127.0.0.0/8")
        response = await handler.get(f"http://rebind.test:{port}/allowed")
        assert response.status_code == 200
        assert hits.paths == ["/allowed"]
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_aiohttp_connector_refuses_loopback_answers(resolver, egress_on) -> None:
    import aiohttp

    resolver.set("rebind.test", "127.0.0.1")
    connector = guarded_tcp_connector_class()()
    try:
        async with aiohttp.ClientSession(connector=connector) as session:
            with pytest.raises(aiohttp.ClientConnectorError, match="Blocked provider connection"):
                await session.get("http://rebind.test:9/")
    finally:
        await connector.close()


# ---------------------------------------------------------------------------
# Scope: provider clients only
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_special_provider_clients_are_not_guarded(local_server, resolver, egress_on) -> None:
    port, hits = local_server
    resolver.set("collector.internal", "127.0.0.1")
    for special in (
        httpxSpecialProvider.LoggingCallback,
        httpxSpecialProvider.GuardrailCallback,
        httpxSpecialProvider.SecretManager,
        httpxSpecialProvider.MCP,
    ):
        client = get_async_httpx_client(llm_provider=special)
        assert client.block_private_egress is False
        response = await client.get(f"http://collector.internal:{port}/{special.value}")
        assert response.status_code == 200
    assert len(hits.paths) == 4


@pytest.mark.asyncio
async def test_llm_provider_clients_are_guarded(local_server, resolver, egress_on) -> None:
    port, hits = local_server
    resolver.set("rebind.test", "127.0.0.1")
    client = get_async_httpx_client(llm_provider=litellm.LlmProviders.OPENAI)
    assert client.block_private_egress is True
    with pytest.raises(httpx.ConnectError):
        await client.get(f"http://rebind.test:{port}/v1/models")
    assert hits.paths == []


def test_sync_factory_guards_provider_callers_only(local_server, resolver, egress_on) -> None:
    port, hits = local_server
    resolver.set("internal.test", "127.0.0.1")
    # Called from outside litellm.llms (as integrations and secret managers do).
    internal = _get_httpx_client()
    assert internal.block_private_egress is False
    assert internal.get(f"http://internal.test:{port}/callback").status_code == 200

    provider = _get_httpx_client(params={"block_private_egress": True})
    assert provider.block_private_egress is True
    with pytest.raises(httpx.ConnectError):
        provider.get(f"http://internal.test:{port}/provider")
    assert hits.paths == ["/callback"]


def test_provider_module_detection() -> None:
    assert egress_guard.is_provider_module("litellm.llms.openai.openai")
    assert egress_guard.is_provider_module("litellm.llms.custom_httpx.llm_http_handler")
    assert egress_guard.is_provider_module("litellm.main")
    assert not egress_guard.is_provider_module("litellm.integrations.langfuse.langfuse")
    assert not egress_guard.is_provider_module("litellm.secret_managers.hashicorp_secret_manager")
    assert not egress_guard.is_provider_module("litellm.proxy.proxy_server")
    assert HTTPHandler().block_private_egress is False


def test_openai_sdk_clients_are_guarded(local_server, resolver, egress_on) -> None:
    from litellm.llms.openai.common_utils import BaseOpenAILLM

    port, hits = local_server
    resolver.set("rebind.test", "127.0.0.1")
    sync_client = BaseOpenAILLM._get_sync_http_client()
    assert sync_client is not None
    with pytest.raises(httpx.ConnectError):
        sync_client.get(f"http://rebind.test:{port}/v1/models")

    async def run_async() -> None:
        async_client = BaseOpenAILLM._get_async_http_client()
        assert async_client is not None
        try:
            with pytest.raises(httpx.ConnectError):
                await async_client.get(f"http://rebind.test:{port}/v1/models")
        finally:
            await async_client.aclose()

    asyncio.run(run_async())
    assert hits.paths == []


@pytest.mark.asyncio
async def test_proxy_shared_session_uses_the_guarded_connector_only_when_enabled(monkeypatch) -> None:
    from litellm.proxy.proxy_server import _initialize_shared_aiohttp_session

    guarded = guarded_tcp_connector_class()
    monkeypatch.setenv("LITELLM_BLOCK_PRIVATE_EGRESS", "true")
    session = await _initialize_shared_aiohttp_session()
    assert session is not None and isinstance(session.connector, guarded)
    await session.close()

    monkeypatch.delenv("LITELLM_BLOCK_PRIVATE_EGRESS")
    session = await _initialize_shared_aiohttp_session()
    assert session is not None and not isinstance(session.connector, guarded)
    await session.close()


@pytest.mark.asyncio
async def test_guarded_transport_does_not_borrow_an_unguarded_shared_session(egress_on) -> None:
    import aiohttp

    unguarded = aiohttp.ClientSession()
    try:
        transport = AsyncHTTPHandler._create_aiohttp_transport(shared_session=unguarded, block_private_egress=True)
        assert transport.client is not unguarded
    finally:
        await unguarded.close()
