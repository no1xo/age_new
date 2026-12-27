"""Bounded synchronous lifecycle bridge for the official asynchronous MCP client.

The runtime owns one long-lived MCP Client session and serializes discovery/calls.
Tool authorization and execution remain the responsibility of ToolRegistry and
ToolExecutor; this module deliberately exposes no policy bypass.
"""
from __future__ import annotations

from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass
import ipaddress
import json
import os
from pathlib import Path
import sys
import threading
import time
from types import MappingProxyType
from typing import Callable, Mapping
from urllib.parse import urlsplit


class MCPClientUnavailable(RuntimeError):
    """The optional official MCP SDK is not installed."""


class MCPClientProtocolError(RuntimeError):
    """The MCP server returned invalid or unsupported discovery data."""


class MCPClientClosed(RuntimeError):
    """The MCP client runtime has already been closed."""


class MCPRequestTimeout(TimeoutError):
    """A bounded MCP request timed out; a remote tool may still have executed."""


@dataclass(frozen=True, slots=True)
class MCPDiscoveredTool:
    name: str
    title: str | None
    description: str | None
    input_schema_json: str
    output_schema_json: str | None
    annotations_json: str | None

    @property
    def input_schema(self) -> dict:
        return json.loads(self.input_schema_json)

    @property
    def output_schema(self) -> dict | None:
        return json.loads(self.output_schema_json) if self.output_schema_json is not None else None

    @property
    def annotations(self) -> dict | None:
        return json.loads(self.annotations_json) if self.annotations_json is not None else None


class MCPClientRuntime:
    """Persistent MCP client session with bounded pagination and cancellable calls."""

    def __init__(
        self,
        server: object,
        *,
        read_timeout_seconds: float = 30.0,
        max_tools: int = 256,
        max_pages: int = 32,
        auth: object | None = None,
    ) -> None:
        if (
            isinstance(read_timeout_seconds, bool)
            or not isinstance(read_timeout_seconds, (int, float))
            or not 0.1 <= float(read_timeout_seconds) <= 300.0
        ):
            raise ValueError("read_timeout_seconds must be between 0.1 and 300 seconds")
        if isinstance(max_tools, bool) or not isinstance(max_tools, int) or not 1 <= max_tools <= 4096:
            raise ValueError("max_tools must be between 1 and 4096")
        if isinstance(max_pages, bool) or not isinstance(max_pages, int) or not 1 <= max_pages <= 128:
            raise ValueError("max_pages must be between 1 and 128")

        try:
            from anyio.from_thread import start_blocking_portal
            from mcp import Client
            from mcp.client.stdio import StdioServerParameters
            from mcp.server import MCPServer
        except ImportError as error:
            raise MCPClientUnavailable(
                "install the optional Age New MCP extra to use MCP transport"
            ) from error

        self._validate_server(server, StdioServerParameters, MCPServer)
        if auth is not None and not isinstance(server, str):
            raise ValueError("HTTP authentication can only be configured for a Streamable HTTP URL")

        self._read_timeout_seconds = float(read_timeout_seconds)
        self._max_tools = max_tools
        self._max_pages = max_pages
        self._lock = threading.RLock()
        self._closed = False
        self._discovered: Mapping[str, MCPDiscoveredTool] = MappingProxyType({})
        self._portal_context = start_blocking_portal()
        self._portal = self._portal_context.__enter__()
        try:
            self._client = self._portal.call(
                self._open_client,
                Client,
                server,
                self._read_timeout_seconds,
                auth,
            )
        except BaseException:
            self._portal_context.__exit__(*sys.exc_info())
            self._closed = True
            raise

        capabilities = getattr(self._client, "server_capabilities", None)
        if capabilities is None or getattr(capabilities, "tools", None) is None:
            self.close()
            raise MCPClientProtocolError("MCP server did not declare the tools capability")

        self.server_info = self._model_dict(getattr(self._client, "server_info", None))
        self.protocol_version = getattr(self._client, "protocol_version", None)
        self.server_capabilities = self._model_dict(capabilities)

    @staticmethod
    async def _open_client(
        client_type: type,
        server: object,
        read_timeout_seconds: float,
        auth: object | None,
    ) -> object:
        options = {
            "read_timeout_seconds": read_timeout_seconds,
            "keep_open_on_network_error": True,
            "validate_tool_results": True,
        }
        if auth is not None:
            options["auth"] = auth
        client = client_type(server, **options)
        await client.__aenter__()
        return client

    @staticmethod
    def _validate_server(server: object, stdio_type: type, server_type: type) -> None:
        if isinstance(server, str):
            parsed = urlsplit(server)
            if (
                parsed.scheme not in {"https", "http"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("MCP HTTP endpoint must be an absolute URL without userinfo, query or fragment")
            try:
                port = parsed.port
            except ValueError:
                raise ValueError("MCP HTTP endpoint has an invalid port") from None
            if port is not None and not 1 <= port <= 65535:
                raise ValueError("MCP HTTP endpoint port is outside the valid range")
            if parsed.scheme == "http":
                host = parsed.hostname.lower()
                is_loopback = host == "localhost"
                try:
                    is_loopback = is_loopback or ipaddress.ip_address(host).is_loopback
                except ValueError:
                    pass
                if not is_loopback:
                    raise ValueError("non-loopback MCP HTTP endpoints must use HTTPS")
            return

        if isinstance(server, stdio_type):
            command = server.command
            if not isinstance(command, str) or not os.path.isabs(command):
                raise ValueError("MCP stdio command must be an absolute executable path")
            executable = Path(command)
            if not executable.is_file() or not os.access(executable, os.X_OK):
                raise ValueError("MCP stdio command must be an existing executable")
            if any(not isinstance(arg, str) or "\x00" in arg for arg in server.args):
                raise ValueError("MCP stdio arguments must be NUL-free strings")
            if server.cwd is not None and not os.path.isabs(server.cwd):
                raise ValueError("MCP stdio working directory must be absolute")
            if server.env is not None:
                for key, value in server.env.items():
                    if (
                        not isinstance(key, str)
                        or not key
                        or "=" in key
                        or "\x00" in key
                        or not isinstance(value, str)
                        or "\x00" in value
                    ):
                        raise ValueError("MCP stdio environment entries must be valid NUL-free strings")
            return

        if isinstance(server, server_type):
            return

        raise TypeError("server must be an HTTPS/loopback HTTP URL, StdioServerParameters or MCPServer")

    @staticmethod
    def _model_dict(value: object | None) -> dict | None:
        if value is None:
            return None
        dump = getattr(value, "model_dump", None)
        if callable(dump):
            result = dump(mode="json", exclude_none=True)
        elif isinstance(value, Mapping):
            result = dict(value)
        else:
            return {"value": str(value)}
        if not isinstance(result, dict):
            raise MCPClientProtocolError("MCP metadata must serialize to a JSON object")
        return result

    @staticmethod
    def _canonical_json(value: object, *, label: str, max_bytes: int) -> str:
        try:
            encoded = json.dumps(
                value,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
        except (TypeError, ValueError):
            raise ValueError(f"{label} must be finite JSON data") from None
        if len(encoded.encode("utf-8")) > max_bytes:
            raise ValueError(f"{label} exceeds its {max_bytes}-byte limit")
        return encoded

    def _ensure_open(self) -> None:
        if self._closed:
            raise MCPClientClosed("MCP client runtime is closed")

    def list_tools(self) -> tuple[MCPDiscoveredTool, ...]:
        """Discover all tool pages with hard bounds; annotations remain untrusted metadata."""
        with self._lock:
            self._ensure_open()
            cursor: str | None = None
            seen_cursors: set[str] = set()
            discovered: list[MCPDiscoveredTool] = []
            for _ in range(self._max_pages):
                page = self._portal.call(self._client.list_tools, cursor=cursor)
                page_tools = getattr(page, "tools", None)
                if not isinstance(page_tools, (list, tuple)):
                    raise MCPClientProtocolError("MCP list_tools returned an invalid tools page")
                for tool in page_tools:
                    name = getattr(tool, "name", None)
                    if not isinstance(name, str) or not name or len(name) > 256:
                        raise MCPClientProtocolError("MCP tool name is invalid")
                    input_schema = getattr(tool, "input_schema", None)
                    if not isinstance(input_schema, Mapping):
                        raise MCPClientProtocolError("MCP tool input schema must be a JSON object")
                    input_schema_json = self._canonical_json(
                        input_schema, label="MCP input schema", max_bytes=262_144,
                    )
                    output_schema = getattr(tool, "output_schema", None)
                    output_schema_json = (
                        self._canonical_json(output_schema, label="MCP output schema", max_bytes=262_144)
                        if output_schema is not None else None
                    )
                    annotations = self._model_dict(getattr(tool, "annotations", None))
                    annotations_json = (
                        self._canonical_json(annotations, label="MCP tool annotations", max_bytes=16_384)
                        if annotations is not None else None
                    )
                    title = getattr(tool, "title", None)
                    description = getattr(tool, "description", None)
                    if title is not None and not isinstance(title, str):
                        raise MCPClientProtocolError("MCP tool title must be text when supplied")
                    if description is not None and not isinstance(description, str):
                        raise MCPClientProtocolError("MCP tool description must be text when supplied")
                    discovered.append(MCPDiscoveredTool(
                        name=name,
                        title=title,
                        description=description,
                        input_schema_json=input_schema_json,
                        output_schema_json=output_schema_json,
                        annotations_json=annotations_json,
                    ))
                    if len(discovered) > self._max_tools:
                        raise MCPClientProtocolError("MCP server exceeded the configured tool count limit")
                next_cursor = getattr(page, "next_cursor", None)
                if next_cursor is None:
                    break
                if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
                    raise MCPClientProtocolError("MCP tool pagination cursor is invalid or repeated")
                seen_cursors.add(next_cursor)
                cursor = next_cursor
            else:
                raise MCPClientProtocolError("MCP tool discovery exceeded the configured page limit")

            names = [tool.name for tool in discovered]
            if len(names) != len(set(names)):
                raise MCPClientProtocolError("MCP server returned duplicate tool names")
            ordered = tuple(sorted(discovered, key=lambda item: item.name))
            self._discovered = MappingProxyType({tool.name: tool for tool in ordered})
            return ordered

    def call_tool(
        self,
        name: str,
        arguments: Mapping[str, object],
        *,
        timeout_seconds: float | None = None,
        cancellation_check: Callable[[], bool] | None = None,
    ) -> object:
        """Call a previously discovered tool once; timeout/cancel never triggers a retry."""
        with self._lock:
            self._ensure_open()
            if not isinstance(name, str) or not name or len(name) > 256:
                raise ValueError("MCP tool name must be non-empty text of at most 256 characters")
            if name not in self._discovered:
                raise KeyError("MCP tool must be discovered before it can be called")
            if not isinstance(arguments, Mapping):
                raise TypeError("MCP tool arguments must be a mapping")
            encoded_arguments = self._canonical_json(
                dict(arguments), label="MCP tool arguments", max_bytes=1_048_576,
            )
            timeout = self._read_timeout_seconds if timeout_seconds is None else timeout_seconds
            if (
                isinstance(timeout, bool)
                or not isinstance(timeout, (int, float))
                or not 0.1 <= float(timeout) <= 300.0
            ):
                raise ValueError("MCP call timeout must be between 0.1 and 300 seconds")
            if cancellation_check is not None and not callable(cancellation_check):
                raise TypeError("cancellation_check must be callable")
            parsed_arguments = json.loads(encoded_arguments)
            deadline = time.monotonic() + float(timeout)
            future = self._portal.start_task_soon(
                self._client.call_tool,
                name,
                parsed_arguments,
                read_timeout_seconds=float(timeout),
            )
            while True:
                try:
                    cancelled = cancellation_check is not None and cancellation_check()
                except BaseException:
                    future.cancel()
                    raise
                if cancelled:
                    future.cancel()
                    raise InterruptedError("MCP tool call was cancelled; remote outcome may be unknown")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    future.cancel()
                    raise MCPRequestTimeout("MCP tool call timed out; remote outcome may be unknown")
                try:
                    return future.result(timeout=min(0.05, remaining))
                except FutureTimeoutError:
                    if future.done():
                        return future.result()
                    continue
                except Exception as error:
                    if any("Timeout" in base.__name__ for base in type(error).__mro__):
                        raise MCPRequestTimeout(
                            "MCP tool call timed out; remote outcome may be unknown"
                        ) from None
                    raise

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._portal.call(self._client.__aexit__, None, None, None)
            finally:
                self._portal_context.__exit__(None, None, None)

    def __enter__(self) -> MCPClientRuntime:
        self._ensure_open()
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()
