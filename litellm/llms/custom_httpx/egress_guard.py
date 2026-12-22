"""
Connection-time guard against provider calls reaching internal addresses.

Opt-in with ``LITELLM_BLOCK_PRIVATE_EGRESS=true``. When on, the HTTP clients
LiteLLM builds for LLM provider calls resolve the destination host themselves
and refuse to open a TCP connection to any resolved address that is not
publicly routable: loopback, RFC 1918, link-local (cloud metadata), CGNAT,
unspecified, reserved, multicast, the IPv6 equivalents, and IPv4 embedded in
IPv6 (IPv4-mapped, NAT64, 6to4).

The check runs after DNS resolution and the connection is made to the address
that was checked, so a name that resolves to a public address when an
``api_base`` is validated and to an internal one when it is used (DNS
rebinding) is still refused. Redirect hops open their connections through the
same path.

``LITELLM_PRIVATE_EGRESS_ALLOWLIST`` is a comma-separated list of exceptions:
an IP or CIDR (``10.20.0.0/16``) allows those resolved addresses, and a host
name allows that exact name (``ollama.internal``) or, written with a leading
``.`` or ``*.``, every name under it (``.svc.cluster.local``).

Only the provider-call clients are guarded: callbacks (OTEL, logging),
guardrails, caches, secret managers, MCP, SSO, the database and Redis keep
their own clients and are not affected. Requests sent through an HTTP(S)
proxy (``HTTP_PROXY``/``HTTPS_PROXY``) are resolved by that proxy, which is
then the egress control point.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import sys
from collections.abc import Iterable, Sequence
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Final, NamedTuple

import anyio
import httpcore

if TYPE_CHECKING:
    import aiohttp

BLOCK_PRIVATE_EGRESS_ENV: Final = "LITELLM_BLOCK_PRIVATE_EGRESS"
PRIVATE_EGRESS_ALLOWLIST_ENV: Final = "LITELLM_PRIVATE_EGRESS_ALLOWLIST"

_IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
_IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

_NAT64_WELL_KNOWN_PREFIX: Final = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL_USE_PREFIX: Final = ipaddress.IPv6Network("64:ff9b:1::/48")

# `is_global` already excludes all of these on supported Pythons; they are
# listed so the policy does not depend on the interpreter's registry version.
_ALWAYS_BLOCKED_NETWORKS: Final[tuple[_IPNetwork, ...]] = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "0.0.0.0/8",  # "this network", includes 0.0.0.0
        "10.0.0.0/8",  # RFC 1918
        "100.64.0.0/10",  # CGNAT (RFC 6598)
        "127.0.0.0/8",  # loopback
        "169.254.0.0/16",  # link-local, cloud metadata (169.254.169.254)
        "172.16.0.0/12",  # RFC 1918
        "192.0.0.0/24",  # IETF protocol assignments
        "192.168.0.0/16",  # RFC 1918
        "198.18.0.0/15",  # benchmarking
        "224.0.0.0/4",  # multicast
        "240.0.0.0/4",  # reserved, includes 255.255.255.255
        "::/128",  # unspecified
        "::1/128",  # loopback
        "fc00::/7",  # unique local (includes fd00:ec2::254 metadata)
        "fe80::/10",  # link-local
        "ff00::/8",  # multicast
    )
)

_TRUE_VALUES: Final = frozenset({"1", "true", "yes", "on"})

# Modules whose HTTP clients carry provider calls. Clients built anywhere else
# (integrations, guardrails, caching, secret managers, proxy internals) are
# left unguarded unless they ask for the guard explicitly.
_PROVIDER_MODULE_PREFIXES: Final = ("litellm.llms.",)
_PROVIDER_MODULES: Final = frozenset(
    {
        "litellm.main",
        "litellm.passthrough.main",
        "litellm.interactions.http_handler",
        "litellm.interactions.agents.http_handler",
    }
)


class PrivateEgressBlockedError(httpcore.ConnectError, OSError):
    """Raised instead of connecting to an address the egress policy refuses.

    A ``httpcore.ConnectError`` so httpx reports it as ``httpx.ConnectError``,
    and an ``OSError`` so aiohttp reports it as a connector error; both reach
    the caller as a connection failure to the provider.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        # aiohttp quotes strerror, not str(exc), in ClientConnectorError.
        self.strerror = message


class EgressAllowlist(NamedTuple):
    networks: tuple[_IPNetwork, ...]
    hosts: frozenset[str]
    host_suffixes: tuple[str, ...]


def private_egress_blocking_enabled() -> bool:
    return os.getenv(BLOCK_PRIVATE_EGRESS_ENV, "").strip().lower() in _TRUE_VALUES


def _normalize_host(host: str) -> str:
    return host.strip().rstrip(".").lower()


@lru_cache(maxsize=8)
def _parse_allowlist(raw: str) -> EgressAllowlist:
    networks: list[_IPNetwork] = []
    hosts: set[str] = set()
    suffixes: list[str] = []
    for item in raw.split(","):
        entry = item.strip()
        if not entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry.strip("[]"), strict=False))
            continue
        except ValueError:
            pass
        if entry.startswith("*."):
            entry = entry[1:]
        name = _normalize_host(entry)
        if entry.startswith("."):
            if name.strip("."):
                suffixes.append("." + name.lstrip("."))
        elif name:
            hosts.add(name)
    return EgressAllowlist(tuple(networks), frozenset(hosts), tuple(suffixes))


def egress_allowlist() -> EgressAllowlist:
    return _parse_allowlist(os.getenv(PRIVATE_EGRESS_ALLOWLIST_ENV, ""))


def _host_is_allowlisted(host: str, allowlist: EgressAllowlist) -> bool:
    name: Final = _normalize_host(host)
    if name in allowlist.hosts:
        return True
    return any(name.endswith(suffix) for suffix in allowlist.host_suffixes)


def _embedded_ipv4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip in _NAT64_WELL_KNOWN_PREFIX or ip in _NAT64_LOCAL_USE_PREFIX:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if ip.sixtofour is not None:
        return ip.sixtofour
    return None


def _parse_ip(address: str) -> _IPAddress:
    # getaddrinfo can return scoped IPv6 ("fe80::1%eth0"); the scope does not
    # change which range the address belongs to.
    return ipaddress.ip_address(address.split("%", 1)[0])


def is_private_egress_address(address: str | _IPAddress) -> bool:
    """True when `address` is not a publicly routable unicast destination."""
    ip: _IPAddress = _parse_ip(address) if isinstance(address, str) else address
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = _embedded_ipv4(ip)
        if embedded is not None:
            return is_private_egress_address(embedded)
    if any(ip in network for network in _ALWAYS_BLOCKED_NETWORKS if network.version == ip.version):
        return True
    return not ip.is_global or ip.is_multicast


def _address_is_allowed(address: str, allowlist: EgressAllowlist) -> bool:
    ip: Final = _parse_ip(address)
    if any(ip in network for network in allowlist.networks if network.version == ip.version):
        return True
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = _embedded_ipv4(ip)
        if embedded is not None and any(embedded in network for network in allowlist.networks if network.version == 4):
            return True
    return not is_private_egress_address(ip)


def permitted_addresses(host: str, addresses: Iterable[str]) -> list[str]:
    """
    The resolved `addresses` of `host` a provider call may connect to.

    Raises PrivateEgressBlockedError when none is permitted. Addresses that are
    refused are dropped, so a name that resolves to both a public and an
    internal address only ever reaches the public one.
    """
    resolved: Final = list(dict.fromkeys(addresses))
    allowlist: Final = egress_allowlist()
    if _host_is_allowlisted(host, allowlist):
        return resolved
    permitted: Final = [address for address in resolved if _address_is_allowed(address, allowlist)]
    if not permitted:
        raise PrivateEgressBlockedError(
            f"Blocked provider connection to {host!r}: it resolves only to non-public addresses "
            f"{resolved}. Set {PRIVATE_EGRESS_ALLOWLIST_ENV} to allow an internal destination."
        )
    return permitted


def _sockaddr_hosts(infos: Sequence[tuple[Any, ...]]) -> list[str]:
    return [str(info[4][0]) for info in infos]


# ---------------------------------------------------------------------------
# httpx (httpcore network backends)
# ---------------------------------------------------------------------------


class GuardedSyncNetworkBackend(httpcore.NetworkBackend):
    """Resolves the host, applies the policy, then connects to a checked address."""

    def __init__(self, inner: httpcore.NetworkBackend | None = None) -> None:
        self._inner = inner if inner is not None else httpcore.SyncBackend()

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        infos: Final = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        addresses: Final = permitted_addresses(host, _sockaddr_hosts(infos))
        options: Final = list(socket_options) if socket_options is not None else None
        last_error: Exception | None = None
        for address in addresses:
            try:
                return self._inner.connect_tcp(
                    address, port, timeout=timeout, local_address=local_address, socket_options=options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as error:
                last_error = error
        assert last_error is not None
        raise last_error

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        return self._inner.connect_unix_socket(path, timeout=timeout, socket_options=socket_options)

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


class GuardedAsyncNetworkBackend(httpcore.AsyncNetworkBackend):
    """Async twin of GuardedSyncNetworkBackend."""

    def __init__(self, inner: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._inner = inner if inner is not None else httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        infos: Final = await anyio.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        addresses: Final = permitted_addresses(host, _sockaddr_hosts(infos))
        options: Final = list(socket_options) if socket_options is not None else None
        last_error: Exception | None = None
        for address in addresses:
            try:
                return await self._inner.connect_tcp(
                    address, port, timeout=timeout, local_address=local_address, socket_options=options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as error:
                last_error = error
        assert last_error is not None
        raise last_error

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        return await self._inner.connect_unix_socket(path, timeout=timeout, socket_options=socket_options)

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def guard_httpx_transport(transport: object) -> bool:
    """
    Route new connections of an httpx HTTP(S)Transport through the guard.

    Only the direct transport is guarded; proxy mounts connect to the proxy,
    which resolves the destination itself. Returns whether a guard was
    installed. TLS still verifies against the request host: httpcore passes
    the origin host as SNI, not the address connected to.
    """
    import httpx

    pool: Final = getattr(transport, "_pool", None)
    if pool is None or getattr(transport, "_litellm_egress_guarded", False):
        return False
    if isinstance(transport, httpx.HTTPTransport) and isinstance(pool, httpcore.ConnectionPool):
        if type(pool) is not httpcore.ConnectionPool:  # HTTPProxy / SOCKSProxy
            return False
        pool._network_backend = GuardedSyncNetworkBackend(pool._network_backend)
    elif isinstance(transport, httpx.AsyncHTTPTransport) and isinstance(pool, httpcore.AsyncConnectionPool):
        if type(pool) is not httpcore.AsyncConnectionPool:
            return False
        pool._network_backend = GuardedAsyncNetworkBackend(pool._network_backend)
    else:
        return False
    setattr(transport, "_litellm_egress_guarded", True)
    return True


def guard_httpx_client(client: object) -> object:
    """Guard the default transport of an httpx Client/AsyncClient in place."""
    guard_httpx_transport(getattr(client, "_transport", None))
    return client


# ---------------------------------------------------------------------------
# aiohttp
# ---------------------------------------------------------------------------


def guarded_tcp_connector_class() -> type[aiohttp.TCPConnector]:
    return _guarded_tcp_connector_class()


@lru_cache(maxsize=1)
def _guarded_tcp_connector_class() -> type[aiohttp.TCPConnector]:
    import aiohttp

    class GuardedTCPConnector(aiohttp.TCPConnector):
        """
        TCPConnector that applies the egress policy to every resolution result.

        aiohttp connects only to the addresses `_resolve_host` returns (IP
        literals and DNS-cache hits included), so filtering them here is a
        check at connection time against the address actually used.
        """

        async def _resolve_host(self, host: str, port: int, traces: Any = None) -> Any:
            results = await super()._resolve_host(host, port, traces=traces)
            permitted = set(permitted_addresses(host, [str(result["host"]) for result in results]))
            return [result for result in results if str(result["host"]) in permitted]

    return GuardedTCPConnector


# ---------------------------------------------------------------------------
# Which clients are provider clients
# ---------------------------------------------------------------------------


def is_provider_module(module_name: str) -> bool:
    return module_name in _PROVIDER_MODULES or module_name.startswith(_PROVIDER_MODULE_PREFIXES)


def caller_is_provider_code(depth: int) -> bool:
    """Whether the frame `depth` levels above the caller belongs to provider code."""
    try:
        frame = sys._getframe(depth + 1)
    except ValueError:
        return False
    return is_provider_module(str(frame.f_globals.get("__name__", "")))
