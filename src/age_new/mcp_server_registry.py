"""Explicit MCP server allowlist with secret-reference based connection setup."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
from types import MappingProxyType
from typing import Callable, Mapping
from urllib.parse import urlsplit

from age_new.mcp_client_runtime import MCPClientRuntime, MCPDiscoveredTool
from age_new.mcp_tool_provider import MCPToolBinding, MCPToolPolicy


class MCPTransport(str, Enum):
    STREAMABLE_HTTP = "streamable_http"
    STDIO = "stdio"


class MCPServerRegistryError(RuntimeError):
    """The MCP server allowlist or frozen registry snapshot is invalid."""


class DuplicateMCPServerError(MCPServerRegistryError):
    """A server ID is already registered."""


class UnknownMCPServerError(MCPServerRegistryError):
    """A requested server ID is not explicitly allowlisted."""


class MCPServerRegistryFrozenError(MCPServerRegistryError):
    """The registry has been frozen and cannot be changed."""


class MCPSecretResolutionError(MCPServerRegistryError):
    """A configured secret reference could not be resolved safely."""


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _validate_http_endpoint(url: str) -> None:
    parsed = urlsplit(url)
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("MCP endpoint must be an absolute URL without userinfo, query or fragment")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("MCP endpoint has an invalid port") from None
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("MCP endpoint port is outside the valid range")
    if parsed.scheme == "http":
        host = parsed.hostname.lower()
        is_loopback = host == "localhost"
        try:
            is_loopback = is_loopback or ipaddress.ip_address(host).is_loopback
        except ValueError:
            pass
        if not is_loopback:
            raise ValueError("non-loopback MCP endpoints must use HTTPS")


@dataclass(frozen=True, slots=True)
class MCPServerConfig:
    """Non-secret, versioned server configuration; secrets are referenced, never stored."""

    server_id: str
    transport: MCPTransport
    auth_context_ref: str = "anonymous"
    configuration_version: str = "1"
    endpoint_url: str | None = None
    stdio_command: str | None = None
    stdio_args: tuple[str, ...] = field(default=(), repr=False)
    stdio_cwd: str | None = None
    stdio_env_secret_refs: Mapping[str, str] = field(default_factory=dict, repr=True)
    read_timeout_seconds: float = 30.0
    max_tools: int = 256
    max_pages: int = 32

    def __post_init__(self) -> None:
        if not isinstance(self.server_id, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", self.server_id):
            raise ValueError("server_id must be a canonical lowercase identifier")
        if not isinstance(self.transport, MCPTransport):
            raise TypeError("transport must be MCPTransport")
        if not isinstance(self.auth_context_ref, str) or not re.fullmatch(
            r"[a-z][a-z0-9_-]{0,63}", self.auth_context_ref,
        ):
            raise ValueError("auth_context_ref must be a non-secret canonical identifier")
        if not isinstance(self.configuration_version, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}", self.configuration_version,
        ):
            raise ValueError("configuration_version must be a canonical version identifier")
        if (
            isinstance(self.read_timeout_seconds, bool)
            or not isinstance(self.read_timeout_seconds, (int, float))
            or not 0.1 <= float(self.read_timeout_seconds) <= 300.0
        ):
            raise ValueError("read_timeout_seconds must be between 0.1 and 300 seconds")
        if isinstance(self.max_tools, bool) or not isinstance(self.max_tools, int) or not 1 <= self.max_tools <= 4096:
            raise ValueError("max_tools must be between 1 and 4096")
        if isinstance(self.max_pages, bool) or not isinstance(self.max_pages, int) or not 1 <= self.max_pages <= 128:
            raise ValueError("max_pages must be between 1 and 128")

        if isinstance(self.stdio_args, str):
            raise TypeError("stdio_args must be a sequence of argument strings")
        if not isinstance(self.stdio_env_secret_refs, Mapping):
            raise TypeError("stdio_env_secret_refs must be a mapping")
        args = tuple(self.stdio_args)
        if any(not isinstance(arg, str) or "\x00" in arg for arg in args):
            raise ValueError("stdio arguments must be NUL-free strings")
        object.__setattr__(self, "stdio_args", args)
        refs = dict(self.stdio_env_secret_refs)
        for key, secret_ref in refs.items():
            if (
                not isinstance(key, str)
                or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", key)
                or not isinstance(secret_ref, str)
                or not re.fullmatch(r"[a-z][a-z0-9_-]{0,127}", secret_ref)
            ):
                raise ValueError("stdio environment secret references must use canonical identifiers")
        object.__setattr__(self, "stdio_env_secret_refs", MappingProxyType(dict(sorted(refs.items()))))

        if self.transport is MCPTransport.STREAMABLE_HTTP:
            if not isinstance(self.endpoint_url, str):
                raise ValueError("Streamable HTTP servers require endpoint_url")
            _validate_http_endpoint(self.endpoint_url)
            if self.stdio_command is not None or args or self.stdio_cwd is not None or refs:
                raise ValueError("Streamable HTTP configuration cannot contain stdio settings")
        else:
            if self.endpoint_url is not None:
                raise ValueError("stdio configuration cannot contain endpoint_url")
            if not isinstance(self.stdio_command, str) or not os.path.isabs(self.stdio_command):
                raise ValueError("stdio_command must be an absolute executable path")
            executable = Path(self.stdio_command)
            if not executable.is_file() or not os.access(executable, os.X_OK):
                raise ValueError("stdio_command must be an existing executable")
            if self.stdio_cwd is not None:
                if not isinstance(self.stdio_cwd, str) or not os.path.isabs(self.stdio_cwd) or not Path(self.stdio_cwd).is_dir():
                    raise ValueError("stdio_cwd must be an existing absolute directory")

    @property
    def config_digest(self) -> str:
        return hashlib.sha256(_canonical_json(self.manifest()).encode("utf-8")).hexdigest()

    def manifest(self) -> dict:
        return {
            "server_id": self.server_id,
            "transport": self.transport.value,
            "auth_context_ref": self.auth_context_ref,
            "configuration_version": self.configuration_version,
            "endpoint_url": self.endpoint_url,
            "stdio_command": self.stdio_command,
            "stdio_args_sha256": hashlib.sha256(
                _canonical_json(list(self.stdio_args)).encode("utf-8")
            ).hexdigest(),
            "stdio_cwd": self.stdio_cwd,
            "stdio_env_secret_refs": dict(self.stdio_env_secret_refs),
            "read_timeout_seconds": float(self.read_timeout_seconds),
            "max_tools": self.max_tools,
            "max_pages": self.max_pages,
        }


@dataclass(frozen=True, slots=True)
class MCPServerRegistrySnapshot:
    servers: tuple[MCPServerConfig, ...]
    revision_digest: str

    def __post_init__(self) -> None:
        servers = tuple(self.servers)
        if any(not isinstance(server, MCPServerConfig) for server in servers):
            raise TypeError("registry snapshot servers must be MCPServerConfig values")
        ids = [server.server_id for server in servers]
        if len(ids) != len(set(ids)):
            raise ValueError("registry snapshot contains duplicate server IDs")
        if ids != sorted(ids):
            raise ValueError("registry snapshot servers must be sorted by server_id")
        expected = hashlib.sha256(
            _canonical_json([server.manifest() for server in servers]).encode("utf-8")
        ).hexdigest()
        if self.revision_digest != expected:
            raise ValueError("MCP server registry snapshot digest does not match its manifest")
        object.__setattr__(self, "servers", servers)

    def resolve_server(self, server_id: str) -> MCPServerConfig:
        for server in self.servers:
            if server.server_id == server_id:
                return server
        raise UnknownMCPServerError("MCP server is not present in the frozen allowlist")

    def open_client(
        self,
        server_id: str,
        *,
        auth_resolver: Callable[[str], object] | None = None,
        secret_resolver: Callable[[str], str] | None = None,
    ) -> MCPClientRuntime:
        """Open only an allowlisted server; credentials are resolved just-in-time."""
        config = self.resolve_server(server_id)
        auth = None
        if config.transport is MCPTransport.STREAMABLE_HTTP:
            if config.auth_context_ref != "anonymous":
                if not callable(auth_resolver):
                    raise MCPSecretResolutionError("configured HTTP auth context has no resolver")
                auth = auth_resolver(config.auth_context_ref)
                if auth is None:
                    raise MCPSecretResolutionError("configured HTTP auth context resolved to no credentials")
            server: object = config.endpoint_url
        else:
            env: dict[str, str] = {}
            if config.stdio_env_secret_refs:
                if not callable(secret_resolver):
                    raise MCPSecretResolutionError("stdio environment secrets have no resolver")
                for variable, secret_ref in config.stdio_env_secret_refs.items():
                    value = secret_resolver(secret_ref)
                    if (
                        not isinstance(value, str)
                        or not value
                        or "\x00" in value
                        or len(value.encode("utf-8")) > 32_768
                    ):
                        raise MCPSecretResolutionError("stdio environment secret resolved to an invalid value")
                    env[variable] = value
            try:
                from mcp.client.stdio import StdioServerParameters
            except ImportError as error:
                raise MCPServerRegistryError("install the optional mcp extra to open stdio servers") from error
            server = StdioServerParameters(
                command=config.stdio_command,
                args=list(config.stdio_args),
                env=env or None,
                cwd=config.stdio_cwd,
            )

        runtime = MCPClientRuntime(
            server,
            read_timeout_seconds=config.read_timeout_seconds,
            max_tools=config.max_tools,
            max_pages=config.max_pages,
            auth=auth,
        )
        runtime._bind_registry_identity(
            self.revision_digest,
            config.server_id,
            config.auth_context_ref,
        )
        return runtime

    def bind_tool(
        self,
        runtime: MCPClientRuntime,
        server_id: str,
        discovered_tool: MCPDiscoveredTool,
        policy: MCPToolPolicy,
    ) -> MCPToolBinding:
        config = self.resolve_server(server_id)
        expected = (self.revision_digest, config.server_id, config.auth_context_ref)
        if getattr(runtime, "_registry_identity", None) != expected:
            raise MCPServerRegistryError(
                "MCP runtime was not opened from this frozen server registry/auth context"
            )
        from age_new.mcp_tool_provider import build_mcp_tool_binding

        return build_mcp_tool_binding(
            runtime,
            discovered_tool,
            policy,
            server_id=config.server_id,
            auth_context_ref=config.auth_context_ref,
            server_config_digest=config.config_digest,
        )


class MCPServerRegistry:
    """Mutable startup allowlist that becomes immutable when frozen."""

    def __init__(self) -> None:
        self._servers: dict[str, MCPServerConfig] = {}
        self._snapshot: MCPServerRegistrySnapshot | None = None

    def register_server(self, config: MCPServerConfig) -> None:
        if self._snapshot is not None:
            raise MCPServerRegistryFrozenError("MCP server registry is frozen")
        if not isinstance(config, MCPServerConfig):
            raise TypeError("config must be MCPServerConfig")
        if config.server_id in self._servers:
            raise DuplicateMCPServerError("MCP server ID is already registered")
        self._servers[config.server_id] = config

    def freeze(self) -> MCPServerRegistrySnapshot:
        if self._snapshot is not None:
            return self._snapshot
        servers = tuple(self._servers[key] for key in sorted(self._servers))
        digest = hashlib.sha256(
            _canonical_json([server.manifest() for server in servers]).encode("utf-8")
        ).hexdigest()
        self._snapshot = MCPServerRegistrySnapshot(servers, digest)
        return self._snapshot
