"""Bounded synchronous lifecycle bridge for the official asynchronous MCP client.

A single long-lived portal task owns the async Client context. Sync callers send
commands to that task; they never enter, use, or exit the Client from unrelated
AnyIO tasks. Tool authorization remains the responsibility of ToolRegistry and
ToolExecutor.
"""
from __future__ import annotations

from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from dataclasses import dataclass
import ipaddress
import json
import os
from pathlib import Path
import re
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


class MCPClientTransportError(RuntimeError):
    """The MCP transport ended without a definitive tool result."""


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


@dataclass(slots=True)
class _MCPCommand:
    kind: str
    future: Future
    cursor: str | None = None
    name: str | None = None
    arguments: dict | None = None
    timeout_seconds: float | None = None
    cancel_flag: threading.Event | None = None
    cancel_reason: str | None = None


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
            from anyio import create_memory_object_stream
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
        self._registry_identity: tuple[str, str, str] | None = None
        self._discovered: Mapping[str, MCPDiscoveredTool] = MappingProxyType({})
        self._create_memory_object_stream = create_memory_object_stream
        self._portal_context = start_blocking_portal()
        self._portal = self._portal_context.__enter__()
        ready: Future = Future()
        self._worker_future = self._portal.start_task_soon(
            self._serve, Client, server, self._read_timeout_seconds, auth, ready,
        )
        try:
            metadata = ready.result(timeout=self._read_timeout_seconds + 5.0)
        except BaseException:
            self._worker_future.cancel()
            self._closed = True
            self._portal_context.__exit__(*sys.exc_info())
            raise

        self.server_info = metadata["server_info"]
        self.protocol_version = metadata["protocol_version"]
        self.server_capabilities = metadata["server_capabilities"]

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
            result = dump(mode="json", exclude_none=True, by_alias=True)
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

    @staticmethod
    async def _execute_call(client: object, command: _MCPCommand) -> None:
        assert command.cancel_flag is not None
        if command.cancel_flag.is_set():
            error = (
                MCPRequestTimeout("MCP tool call timed out; remote outcome may be unknown")
                if command.cancel_reason == "timeout"
                else InterruptedError("MCP tool call was cancelled; remote outcome may be unknown")
            )
            command.future.set_exception(error)
            return

        import anyio

        done = anyio.Event()

        async def invoke() -> None:
            try:
                # Use the low-level session call: Client.call_tool performs
                # automatic HEADER_MISMATCH retries and input/extension round trips.
                # A tool execution adapter must not hide retries or side effects.
                result = await client.session.call_tool(
                    command.name,
                    command.arguments,
                    read_timeout_seconds=command.timeout_seconds,
                )
            except BaseException as error:
                if command.cancel_flag.is_set():
                    if command.cancel_reason == "timeout":
                        command.future.set_exception(
                            MCPRequestTimeout("MCP tool call timed out; remote outcome may be unknown")
                        )
                    else:
                        command.future.set_exception(
                            InterruptedError("MCP tool call was cancelled; remote outcome may be unknown")
                        )
                elif any("Timeout" in base.__name__ for base in type(error).__mro__):
                    command.future.set_exception(
                        MCPRequestTimeout("MCP tool call timed out; remote outcome may be unknown")
                    )
                elif isinstance(error, Exception):
                    # A tool request that loses its stdio/HTTP transport has no
                    # definitive result. Normalize SDK/AnyIO-specific exceptions
                    # so execution providers can invalidate every session sharing
                    # this client and preserve the side effect as outcome-unknown.
                    command.future.set_exception(MCPClientTransportError(
                        "MCP tool call ended without a definitive remote response"
                    ))
                else:
                    command.future.set_exception(error)
            else:
                command.future.set_result(result)
            finally:
                done.set()

        async def watch_cancellation(task_group: object) -> None:
            while not done.is_set():
                if command.cancel_flag.is_set():
                    task_group.cancel_scope.cancel()
                    return
                await anyio.sleep(0.02)

        async with anyio.create_task_group() as task_group:
            task_group.start_soon(invoke)
            task_group.start_soon(watch_cancellation, task_group)

    async def _serve(
        self,
        client_type: type,
        server: object,
        read_timeout_seconds: float,
        auth: object | None,
        ready: Future,
    ) -> None:
        import anyio

        send_stream, receive_stream = self._create_memory_object_stream(0)
        self._send_stream = send_stream
        options = {
            "read_timeout_seconds": read_timeout_seconds,
            "keep_open_on_network_error": True,
            "validate_tool_results": True,
        }
        if auth is not None:
            options["auth"] = auth
        try:
            async with send_stream, receive_stream:
                async with client_type(server, **options) as client:
                    capabilities = getattr(client, "server_capabilities", None)
                    if capabilities is None or getattr(capabilities, "tools", None) is None:
                        raise MCPClientProtocolError("MCP server did not declare the tools capability")
                    if not ready.done():
                        ready.set_result({
                            "server_info": self._model_dict(getattr(client, "server_info", None)),
                            "protocol_version": getattr(client, "protocol_version", None),
                            "server_capabilities": self._model_dict(capabilities),
                        })
                    async for command in receive_stream:
                        if command.kind == "close":
                            if not command.future.done():
                                command.future.set_result(None)
                            break
                        try:
                            if command.kind == "list_tools":
                                result = await client.list_tools(cursor=command.cursor)
                                command.future.set_result(result)
                            elif command.kind == "call_tool":
                                await self._execute_call(client, command)
                            else:
                                raise MCPClientProtocolError("unknown internal MCP client command")
                        except BaseException as error:
                            if not command.future.done():
                                command.future.set_exception(error)
        except BaseException as error:
            if not ready.done():
                ready.set_exception(error)
            raise

    async def _enqueue(self, command: _MCPCommand) -> None:
        await self._send_stream.send(command)

    def _ensure_open(self) -> None:
        if self._closed:
            raise MCPClientClosed("MCP client runtime is closed")

    def _submit(self, command: _MCPCommand, *, timeout_seconds: float) -> object:
        self._portal.call(self._enqueue, command)
        try:
            return command.future.result(timeout=timeout_seconds)
        except FutureTimeoutError:
            raise MCPRequestTimeout("MCP client command timed out") from None

    def list_tools(self) -> tuple[MCPDiscoveredTool, ...]:
        """Discover all tool pages with hard bounds; annotations remain untrusted metadata."""
        with self._lock:
            self._ensure_open()
            cursor: str | None = None
            seen_cursors: set[str] = set()
            discovered: list[MCPDiscoveredTool] = []
            for _ in range(self._max_pages):
                command = _MCPCommand("list_tools", Future(), cursor=cursor)
                page = self._submit(
                    command, timeout_seconds=self._read_timeout_seconds + 1.0,
                )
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

    def _bind_registry_identity(
        self,
        registry_digest: str,
        server_id: str,
        auth_context_ref: str,
    ) -> None:
        """Bind this live client to one frozen allowlist entry exactly once."""
        if (
            not isinstance(registry_digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", registry_digest)
            or not isinstance(server_id, str)
            or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", server_id)
            or not isinstance(auth_context_ref, str)
            or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", auth_context_ref)
        ):
            raise ValueError("MCP registry identity is invalid")
        with self._lock:
            self._ensure_open()
            if self._registry_identity is not None:
                raise MCPClientProtocolError("MCP client is already bound to a server registry identity")
            self._registry_identity = (registry_digest, server_id, auth_context_ref)

    def get_discovered_tool(self, name: str) -> MCPDiscoveredTool | None:
        """Return the immutable descriptor from the current pinned discovery snapshot."""
        with self._lock:
            self._ensure_open()
            return self._discovered.get(name)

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

            command = _MCPCommand(
                "call_tool",
                Future(),
                name=name,
                arguments=json.loads(encoded_arguments),
                timeout_seconds=float(timeout),
                cancel_flag=threading.Event(),
            )
            self._portal.call(self._enqueue, command)
            deadline = time.monotonic() + float(timeout)
            while True:
                try:
                    cancelled = cancellation_check is not None and cancellation_check()
                except BaseException:
                    command.cancel_reason = "cancelled"
                    command.cancel_flag.set()
                    raise
                if cancelled:
                    command.cancel_reason = "cancelled"
                    command.cancel_flag.set()
                    raise InterruptedError("MCP tool call was cancelled; remote outcome may be unknown")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    command.cancel_reason = "timeout"
                    command.cancel_flag.set()
                    raise MCPRequestTimeout("MCP tool call timed out; remote outcome may be unknown")
                try:
                    return command.future.result(timeout=min(0.05, remaining))
                except FutureTimeoutError:
                    if command.future.done():
                        return command.future.result()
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
            command = _MCPCommand("close", Future())
            try:
                self._portal.call(self._enqueue, command)
                command.future.result(timeout=self._read_timeout_seconds + 5.0)
                self._worker_future.result(timeout=self._read_timeout_seconds + 5.0)
            finally:
                self._closed = True
                self._portal_context.__exit__(None, None, None)

    def __enter__(self) -> MCPClientRuntime:
        self._ensure_open()
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()
