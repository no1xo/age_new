"""Bounded Cua Driver MCP adapter; only locally authored desktop tools reach ToolExecutor."""
from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
import hmac
import platform
import plistlib
from pathlib import Path
import re
import subprocess
import tempfile
import time
from typing import Callable, Mapping
from uuid import uuid4

from age_new.domain.ids import ExecutionSessionId, ResourceId
from age_new.domain.resource_leases import CHROMIUM_BROWSER_RESOURCE_ID, ResourceKind
from age_new.mcp_client_runtime import (
    MCPClientClosed, MCPClientRuntime, MCPClientTransportError,
)
from age_new.model_registry import ToolDefinition
from age_new.tool_registry import ToolRegistration, ToolRegistry
from age_new.tool_executor import ToolExecutionNotDispatched, ToolExecutionOutcomeUnknown


_LABEL_SECRET = re.compile(
    r"(password|passcode|otp|one[- ]time|cvv|cvc|card|iban|secret|token|"
    r"api.?key|ssn|passport|national.?id|email|phone|mobile|address|"
    r"şifre|sifre|parola|kart|doğrulama|tckn)",
    re.IGNORECASE,
)
_VALUE_SECRET = re.compile(
    r"(?:bearer\s+[A-Za-z0-9._~+/-]{16,}|sk-[A-Za-z0-9_-]{20,}|"
    r"gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})",
    re.IGNORECASE,
)
_CLICKABLE_ROLES = {
    "button", "push button", "link", "checkbox", "check box", "radio",
    "radio button", "tab", "menu item", "menuitem", "toggle button", "togglebutton",
}
_EDITABLE_ROLES = {
    "axtextfield", "axtextview", "edit", "text", "text field", "textbox",
    "text box", "entry", "editable text", "search box", "combobox", "combo box",
    "spin button",
}
_KEY_NAME_PATTERN = re.compile(
    r"^(?:enter|return|tab|escape|space|backspace|delete|insert|home|end|"
    r"pageup|pagedown|up|down|left|right|f(?:[1-9]|1[0-2])|[A-Za-z0-9])$"
)

_CHILD_ENV_ALLOWLIST = {
    "PATH", "HOME", "TMPDIR", "TMP", "TEMP", "DISPLAY", "WAYLAND_DISPLAY",
    "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "XDG_DATA_DIRS",
    "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP", "LANG", "LC_ALL", "LC_CTYPE",
    "SYSTEMROOT", "WINDIR", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
    "HOMEDRIVE", "HOMEPATH", "PATHEXT", "USER", "LOGNAME", "SHELL",
    "GTK_A11Y", "NO_AT_BRIDGE", "QT_ACCESSIBILITY",
}
_REQUIRED_REMOTE_TOOLS = {
    "start_session", "end_session", "list_windows", "get_window_state",
    "click", "set_value", "press_key",
}

_CHROMIUM_BUNDLE_IDS = {
    "com.google.chrome", "org.chromium.chromium",
    "com.brave.browser", "com.microsoft.edgemac",
}
_CHROMIUM_EXECUTABLE_NAMES = {
    "chrome", "chrome.exe", "google-chrome", "google-chrome-stable",
    "googlechrome", "chromium", "chromium-browser",
    "brave", "brave.exe", "brave-browser", "msedge", "msedge.exe",
    "microsoft-edge", "microsoft-edge-stable",
}


def _is_chromium_browser_identity(identity: tuple[str, str | None, float]) -> bool:
    executable, bundle_id, _created_after = identity
    bundle = bundle_id.casefold() if isinstance(bundle_id, str) else ""
    executable_name = Path(executable).name.casefold()
    return bundle in _CHROMIUM_BUNDLE_IDS or executable_name in _CHROMIUM_EXECUTABLE_NAMES



class CuaDesktopProviderError(RuntimeError):
    """The bounded Cua Driver MCP server or its local desktop contract failed."""


class CuaDriverRefusal(CuaDesktopProviderError):
    """A structured Cua refusal; it is not inferred from diagnostic text."""

    def __init__(self, tool_name: str, refusal_code: str, effect: str | None) -> None:
        self.tool_name = tool_name
        self.refusal_code = refusal_code
        self.effect = effect
        self.dispatch_outcome = "not_dispatched" if effect == "refused" else "unknown"
        super().__init__(
            f"Cua Driver refused {tool_name} with code {refusal_code}"
        )


@dataclass(slots=True)
class _DesktopObservation:
    sequence: int
    revision: int
    observed_at: datetime
    snapshot_hash: str
    payload: dict
    element_tokens: dict[str, str]


@dataclass(slots=True)
class _DesktopSession:
    session_id: str
    execution_session_id: ExecutionSessionId
    pid: int
    window_id: int
    driver_session: str
    resource_id: ResourceId
    current: _DesktopObservation | None = None
    redacted_fields: set[tuple[str, str]] = field(default_factory=set)
    closed: bool = False


class CuaDriverDesktopProvider:
    """Cua Driver via private bounded stdio MCP, never via its standard permission mode."""

    provider_ref = "age-new.cua-driver-bounded-mcp"
    provider_version = "0.1.0"
    resource_kind = ResourceKind.DESKTOP
    CUA_DRIVER_VERSION = "0.79.3"

    def __init__(
        self,
        *,
        allowed_executables: tuple[str, ...] = (),
        allowed_bundle_ids: tuple[str, ...] = (),
        action_timeout_seconds: float = 15.0,
        max_elements: int = 40,
        runtime_factory: Callable | None = None,
        binary_path: str,
        expected_binary_sha256: str,
    ) -> None:
        if isinstance(action_timeout_seconds, bool) or not isinstance(action_timeout_seconds, (int, float)) or not 1 <= action_timeout_seconds <= 30:
            raise ValueError("action_timeout_seconds must be between 1 and 30")
        if isinstance(max_elements, bool) or not isinstance(max_elements, int) or not 1 <= max_elements <= 40:
            raise ValueError("max_elements must be between 1 and 40")
        executables = tuple(self._canonical_executable(item) for item in allowed_executables)
        bundles = tuple(self._validate_bundle_id(item) for item in allowed_bundle_ids)
        if not executables and not bundles:
            raise ValueError("at least one exact allowed executable or macOS bundle ID is required")
        if len(executables) != len(set(executables)) or len(bundles) != len(set(bundles)):
            raise ValueError("allowed applications must be unique")
        self.allowed_executables = executables
        self.allowed_bundle_ids = bundles
        self.action_timeout_seconds = float(action_timeout_seconds)
        self.max_elements = max_elements
        if not isinstance(expected_binary_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_binary_sha256):
            raise ValueError("expected_binary_sha256 must be a lowercase SHA-256 digest")
        self._runtime_factory = runtime_factory
        self._binary_path = Path(binary_path)
        self._expected_binary_sha256 = expected_binary_sha256
        self._sessions: dict[str, _DesktopSession] = {}
        self._approved_processes: dict[int, tuple[str, str | None, float]] = {}
        self._closed = False
        self._failed = False
        self._runtime = None
        self._tempdir = tempfile.TemporaryDirectory(prefix="age-new-cua-bounded-")
        self._manifest_path = Path(self._tempdir.name) / "capability-manifest.yaml"
        self._write_capability_manifest()
        self.provider_config_digest = sha256(json.dumps({
            "provider_version": self.provider_version,
            "cua_driver_version": self.CUA_DRIVER_VERSION,
            "allowed_executables": self.allowed_executables,
            "allowed_bundle_ids": self.allowed_bundle_ids,
            "binary_path": str(self._binary_path),
            "expected_binary_sha256": self._expected_binary_sha256,
            "action_timeout_seconds": self.action_timeout_seconds,
            "max_elements": self.max_elements,
            "permission_mode": "bounded",
            "tools": sorted(_REQUIRED_REMOTE_TOOLS),
        }, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        try:
            self._runtime = self._create_runtime()
            discovered = {tool.name: tool for tool in self._runtime.list_tools()}
            missing = _REQUIRED_REMOTE_TOOLS - set(discovered)
            if missing:
                raise CuaDesktopProviderError(
                    "Cua Driver MCP server is missing required tools: " + ", ".join(sorted(missing))
                )
            self._validate_remote_contract(discovered)
        except Exception:
            if self._runtime is not None:
                with suppress(Exception):
                    self._runtime.close()
            self._tempdir.cleanup()
            raise

    @staticmethod
    def _canonical_executable(value: str) -> str:
        if not isinstance(value, str) or not value or not Path(value).is_absolute():
            raise ValueError("allowed executable paths must be absolute")
        path = Path(value)
        if not path.is_file():
            raise ValueError("allowed executable path must identify an existing file")
        return os.path.normcase(str(path.resolve(strict=True)))

    @staticmethod
    def _validate_bundle_id(value: str) -> str:
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", value):
            raise ValueError("allowed macOS bundle IDs must be reverse-domain identifiers")
        return value

    def _write_capability_manifest(self) -> None:
        app_entries = []
        for path in self.allowed_executables:
            app_entries.append(
                "    - executable: " + json.dumps(path) + "\n"
                "      launch: false\n"
                "      windows: all\n"
                "      terminate: deny"
            )
        for bundle in self.allowed_bundle_ids:
            app_entries.append(
                "    - bundle_id: " + json.dumps(bundle) + "\n"
                "      launch: false\n"
                "      windows: all\n"
                "      terminate: deny"
            )
        manifest = (
            "version: 3\n"
            "expires_after: 8h\n"
            "idle_timeout: 30m\n"
            "allow:\n"
            "  tools:\n"
            + "".join("    - " + name + "\n" for name in sorted(_REQUIRED_REMOTE_TOOLS))
            + "resources:\n"
            "  apps:\n"
            + "\n".join(app_entries) + "\n"
            "  desktop:\n"
            "    display: false\n"
        )
        self._manifest_path.write_text(manifest, encoding="utf-8")
        os.chmod(self._manifest_path, 0o600)

    def _create_runtime(self):
        if self._closed:
            raise CuaDesktopProviderError("provider is closed")
        binary = self._binary_path
        if not binary.is_absolute() or not binary.is_file() or not os.access(binary, os.X_OK):
            raise CuaDesktopProviderError("Cua Driver MCP executable must be an absolute executable file")
        try:
            binary_digest = sha256(binary.read_bytes()).hexdigest()
        except OSError as error:
            raise CuaDesktopProviderError("could not hash the configured Cua Driver binary") from error
        if not hmac.compare_digest(binary_digest, self._expected_binary_sha256):
            raise CuaDesktopProviderError("configured Cua Driver binary SHA-256 does not match the trusted pin")
        if self._runtime_factory is None:
            try:
                version = subprocess.run(
                    [str(binary), "--version"], capture_output=True, text=True,
                    timeout=5, check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as error:
                raise CuaDesktopProviderError("could not verify the configured Cua Driver binary") from error
            if version.returncode != 0 or self.CUA_DRIVER_VERSION not in (version.stdout + version.stderr):
                raise CuaDesktopProviderError(
                    "configured Cua Driver binary version does not match " + self.CUA_DRIVER_VERSION
                )
        env = {
            key: value for key, value in os.environ.items()
            if key.upper() in _CHILD_ENV_ALLOWLIST
        }
        cua_home = Path(self._tempdir.name) / "cua-home"
        cua_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        env.update({
            "CUA_HOME": str(cua_home),
            "CUA_TELEMETRY": "0",
            "DO_NOT_TRACK": "1",
            "CUA_DRIVER_PERMISSION_MODE": "bounded",
            "CUA_DRIVER_CAPABILITY_MANIFEST_FILE": str(self._manifest_path),
            "CUA_DRIVER_CAPABILITY_MANIFEST_APPROVED": "1",
            "XDG_CONFIG_HOME": str(Path(self._tempdir.name) / "config"),
            "XDG_CACHE_HOME": str(Path(self._tempdir.name) / "cache"),
        })
        args = ["mcp", "--direct", "--legacy-mcp", "--text-only"]
        if self._runtime_factory is not None:
            return self._runtime_factory(str(binary), args, env)
        try:
            from mcp.client.stdio import StdioServerParameters
        except ImportError as error:
            raise CuaDesktopProviderError("install the optional MCP SDK extra") from error
        server = StdioServerParameters(
            command=str(binary),
            args=args,
            env=env,
            cwd=self._tempdir.name,
        )
        return MCPClientRuntime(
            server,
            read_timeout_seconds=self.action_timeout_seconds,
            max_tools=128,
            max_pages=8,
        )

    @staticmethod
    def _validate_remote_contract(discovered: Mapping[str, object]) -> None:
        required_properties = {
            "list_windows": {"pid", "on_screen_only"},
            "get_window_state": {
                "pid", "window_id", "session", "include_accessibility_tree",
                "include_screenshot", "max_elements", "max_depth", "max_dimension",
                "max_image_dimension", "tree_format", "timeout_ms",
            },
            "click": {"target", "delivery_mode", "element_token", "session", "button", "count"},
            "set_value": {"pid", "element_token", "session", "value"},
            "press_key": {
                "pid", "element_token", "session", "key", "modifiers",
                "delivery_mode", "scope",
            },
            "start_session": {"session"},
            "end_session": {"session"},
        }
        for name, required in required_properties.items():
            schema = discovered[name].input_schema
            properties = schema.get("properties", {})
            if not isinstance(properties, Mapping) or not required.issubset(properties):
                raise CuaDesktopProviderError(
                    "Cua Driver " + name + " input schema does not match the pinned local adapter contract"
                )

    def _call(self, name: str, arguments: Mapping[str, object], *, timeout: float | None = None, cancelled=None) -> dict:
        if self._runtime is None or self._closed:
            raise CuaDesktopProviderError("Cua Driver MCP runtime is closed")
        if self._failed:
            raise CuaDesktopProviderError("Cua Driver MCP runtime is unavailable after an ambiguous transport failure")
        result = self._runtime.call_tool(
            name,
            arguments,
            timeout_seconds=min(self.action_timeout_seconds, timeout or self.action_timeout_seconds),
            cancellation_check=cancelled,
        )
        structured = getattr(result, "structured_content", None)
        if getattr(result, "is_error", False):
            if isinstance(structured, Mapping):
                refusal = structured.get("refusal")
                nested = refusal if isinstance(refusal, Mapping) else {}
                code = structured.get("code")
                if not isinstance(code, str):
                    code = nested.get("code")
                effect = structured.get("effect")
                if not isinstance(effect, str):
                    effect = nested.get("effect")
                if isinstance(code, str) and code:
                    raise CuaDriverRefusal(
                        name, code, effect if isinstance(effect, str) else None,
                    )
            raise CuaDesktopProviderError("Cua Driver MCP tool returned isError=true: " + name)
        if not isinstance(structured, Mapping):
            raise CuaDesktopProviderError("Cua Driver MCP tool did not return structured JSON: " + name)
        return dict(structured)

    def _call_side_effect(
        self,
        session: _DesktopSession,
        name: str,
        arguments: Mapping[str, object],
        *,
        timeout: float | None,
        cancelled,
    ) -> dict:
        """Preserve definite pre-dispatch refusals and fail closed on ambiguity."""
        try:
            return self._session_call(
                session, name, arguments, timeout=timeout, cancelled=cancelled,
            )
        except CuaDriverRefusal as error:
            if error.dispatch_outcome == "not_dispatched":
                raise ToolExecutionNotDispatched(
                    f"cua_{name}_refused_before_dispatch"
                ) from None
            raise ToolExecutionOutcomeUnknown(
                f"cua_{name}_dispatch_outcome_unknown"
            ) from None
        except (ToolExecutionNotDispatched, ToolExecutionOutcomeUnknown):
            raise
        except Exception:
            raise ToolExecutionOutcomeUnknown(
                f"cua_{name}_dispatch_or_result_unknown"
            ) from None

    def _session_call(self, session: _DesktopSession, name: str, arguments: Mapping[str, object], *, timeout: float | None = None, cancelled=None) -> dict:
        """Fail the shared CUA runtime closed after an ambiguous transport failure."""
        try:
            return self._call(name, arguments, timeout=timeout, cancelled=cancelled)
        except (
            MCPClientClosed, MCPClientTransportError, TimeoutError,
            InterruptedError, ConnectionError, OSError,
        ):
            # One stdio MCP process owns every logical desktop session. Once a
            # request may still be executing remotely, no session may issue a
            # follow-up action until a fresh provider/runtime is constructed.
            self._failed = True
            for active in self._sessions.values():
                active.closed = True
                active.current = None
            raise

    @staticmethod
    def _bundle_id_for_executable(executable: str) -> str | None:
        if platform.system() != "Darwin":
            return None
        path = Path(executable)
        for parent in (path, *path.parents):
            if parent.suffix.lower() != ".app":
                continue
            info = parent / "Contents" / "Info.plist"
            try:
                with info.open("rb") as stream:
                    value = plistlib.load(stream).get("CFBundleIdentifier")
            except (OSError, ValueError, plistlib.InvalidFileException):
                return None
            return value if isinstance(value, str) and value else None
        return None

    def _resolve_process_identity(self, pid: int) -> tuple[str, str | None, float]:
        """Resolve executable, bundle identity and process creation time on the host."""
        try:
            import psutil
        except ImportError as error:
            raise CuaDesktopProviderError(
                "install the optional CUA extra to enable trusted process identity"
            ) from error
        try:
            process = psutil.Process(pid)
            created_before = process.create_time()
            executable = process.exe()
            created_after = psutil.Process(pid).create_time()
        except (psutil.Error, OSError, ValueError) as error:
            raise PermissionError("could not verify the desktop process identity") from error
        if not executable or executable.endswith(" (deleted)") or created_before != created_after:
            raise PermissionError("desktop process identity is unavailable or changed during inspection")
        try:
            resolved = os.path.normcase(str(Path(executable).resolve(strict=True)))
        except (OSError, RuntimeError) as error:
            raise PermissionError("could not resolve the desktop process executable") from error
        bundle_id = self._bundle_id_for_executable(resolved)
        if (
            resolved not in self.allowed_executables
            and (bundle_id is None or bundle_id not in self.allowed_bundle_ids)
        ):
            raise PermissionError("process executable or bundle ID is not in the host allowlist")
        return resolved, bundle_id, float(created_after)

    def discover_windows(self, pid: int) -> list[dict[str, object]]:
        """Trusted host-side discovery; the model cannot choose a process or window."""
        if isinstance(pid, bool) or not isinstance(pid, int) or not 1 <= pid <= 4_294_967_295:
            raise ValueError("pid must be a positive 32-bit process identifier")
        identity = self._resolve_process_identity(pid)
        self._approved_processes[pid] = identity
        windows = self._call("list_windows", {"pid": pid, "on_screen_only": True}).get("windows", [])
        return [
            {
                "window_id": item["window_id"],
                "title": str(item.get("title", ""))[:200],
                "app_name": str(item.get("app_name", ""))[:120],
            }
            for item in windows
            if item.get("pid") == pid and isinstance(item.get("window_id"), int)
            and item["window_id"] > 0 and item.get("is_on_screen") is True
        ]

    def open_session(
        self,
        execution_session_id: ExecutionSessionId,
        *,
        pid: int,
        window_id: int,
        session_id: str | None = None,
    ) -> str:
        if self._closed:
            raise CuaDesktopProviderError("desktop provider is closed")
        if self._failed:
            raise CuaDesktopProviderError("desktop provider is unavailable after an ambiguous transport failure")
        if not isinstance(execution_session_id, ExecutionSessionId):
            raise TypeError("execution_session_id must be ExecutionSessionId")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid < 1:
            raise ValueError("pid must be a positive process identifier")
        if isinstance(window_id, bool) or not isinstance(window_id, int) or window_id < 1:
            raise ValueError("window_id must be a positive integer")
        session_id = session_id or uuid4().hex
        if not isinstance(session_id, str) or not re.fullmatch(r"[a-f0-9]{32}", session_id):
            raise ValueError("session_id must be a 32-character lowercase hex identifier")
        if pid not in self._approved_processes:
            raise PermissionError("process must be discovered and approved by the trusted host first")
        current_identity = self._resolve_process_identity(pid)
        if current_identity != self._approved_processes[pid]:
            raise PermissionError("desktop PID was reused for a different application identity")
        windows = self._call("list_windows", {"pid": pid, "on_screen_only": True}).get("windows", [])
        if not any(
            item.get("pid") == pid and item.get("window_id") == window_id
            and item.get("is_on_screen") is True for item in windows
        ):
            raise PermissionError("window is not a visible window of the approved process")
        if session_id in self._sessions:
            raise ValueError("session_id is already registered")
        driver_session = "age-new-" + session_id
        self._call("start_session", {"session": driver_session})
        # The lease identifies the physical native window, not this logical
        # CUA session. Multiple sessions targeting the same PID/window must
        # contend for one exclusive desktop resource.
        # Age Work controls the user's Chromium tabs while CUA controls the
        # native desktop window. Both must contend for one workspace-scoped
        # exclusive lock; until native tab/window identity can be correlated,
        # the Chromium application resource is intentionally coarse-grained.
        resource_id = (
            CHROMIUM_BROWSER_RESOURCE_ID
            if _is_chromium_browser_identity(current_identity)
            else ResourceId(
                "cua-desktop-window:"
                f"{pid}:{window_id}:"
                + sha256(json.dumps(current_identity, separators=(",", ":")).encode()).hexdigest()[:16]
            )
        )
        self._sessions[session_id] = _DesktopSession(
            session_id, execution_session_id, pid, window_id, driver_session,
            resource_id,
        )
        return session_id

    def close_session(self, session_id: str) -> None:
        session = self._sessions.pop(session_id, None)
        if session is None:
            return
        session.closed = True
        self._call("end_session", {"session": session.driver_session})

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        sessions = tuple(self._sessions.values())
        self._sessions.clear()
        for session in sessions:
            session.closed = True
        try:
            if self._runtime is not None:
                # Bound the entire best-effort session cleanup, not each session
                # independently. Reserve the remaining shutdown path for closing
                # the MCP runtime even when a remote end_session call stalls.
                cleanup_deadline = time.monotonic() + self.action_timeout_seconds
                for session in (() if self._failed else sessions):
                    remaining = cleanup_deadline - time.monotonic()
                    if remaining < 0.1:
                        break
                    try:
                        self._runtime.call_tool(
                            "end_session", {"session": session.driver_session},
                            timeout_seconds=min(self.action_timeout_seconds, remaining),
                        )
                    except Exception:
                        continue
                self._runtime.close()
        finally:
            self._runtime = None
            self._tempdir.cleanup()

    def resource_id(self, arguments) -> ResourceId:
        return self._get_session(arguments).resource_id

    def execute(self, invocation, *, before_side_effect, side_effect_guard):
        session = self._get_session(invocation.arguments)
        if invocation.execution_session_id != str(session.execution_session_id):
            raise PermissionError("desktop session belongs to another execution session")
        if invocation.resource_id != str(session.resource_id):
            raise PermissionError("desktop invocation resource does not match its session")
        if session.closed:
            raise CuaDesktopProviderError("desktop session is closed")
        if invocation.tool_name == "desktop_inspect_v1":
            # Resource-scoped reads must enter the same fenced guard as actions;
            # ToolExecutor validates the lease and policy decision at this boundary.
            with side_effect_guard():
                if invocation.is_cancelled():
                    raise InterruptedError("desktop inspection cancelled before read")
                return self._observe(
                    session, timeout=self._remaining(invocation), cancelled=invocation.is_cancelled,
                )
        if invocation.tool_name == "desktop_click_v1":
            return self._click(invocation, session, side_effect_guard)
        if invocation.tool_name == "desktop_set_value_v1":
            return self._set_value(invocation, session, side_effect_guard)
        if invocation.tool_name == "desktop_press_key_v1":
            return self._press_key(invocation, session, side_effect_guard)
        raise ValueError("unsupported Cua Driver desktop tool")

    def register_tools(self, registry: ToolRegistry) -> None:
        registry.register_provider(self)
        inspect = {
            "type": "object",
            "properties": {"session_id": {"type": "string", "minLength": 32, "maxLength": 32}},
            "required": ["session_id"],
            "additionalProperties": False,
        }
        click = {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "minLength": 32, "maxLength": 32},
                "expected_revision": {"type": "integer", "minimum": 1},
                "expected_snapshot_hash": {"type": "string", "minLength": 64, "maxLength": 64},
                "target_ref": {"type": "string", "minLength": 6, "maxLength": 16},
            },
            "required": ["session_id", "expected_revision", "expected_snapshot_hash", "target_ref"],
            "additionalProperties": False,
        }
        set_value = {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "minLength": 32, "maxLength": 32},
                "expected_revision": {"type": "integer", "minimum": 1},
                "expected_snapshot_hash": {"type": "string", "minLength": 64, "maxLength": 64},
                "target_ref": {"type": "string", "minLength": 6, "maxLength": 16},
                "value": {"type": "string", "maxLength": 4096},
            },
            "required": ["session_id", "expected_revision", "expected_snapshot_hash", "target_ref", "value"],
            "additionalProperties": False,
        }
        press_key = {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "minLength": 32, "maxLength": 32},
                "expected_revision": {"type": "integer", "minimum": 1},
                "expected_snapshot_hash": {"type": "string", "minLength": 64, "maxLength": 64},
                "target_ref": {"type": "string", "minLength": 6, "maxLength": 16},
                "key": {
                    "type": "string",
                    "maxLength": 12,
                },
                "modifiers": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["primary", "shift"]},
                    "maxItems": 2,
                    "uniqueItems": True,
                },
            },
            "required": ["session_id", "expected_revision", "expected_snapshot_hash", "target_ref", "key"],
            "additionalProperties": False,
        }
        for name, schema, capability, action, side_effect, approval in (
            ("desktop_inspect_v1", inspect, "desktop.inspect", "inspect", False, False),
            ("desktop_click_v1", click, "desktop.click", "click", True, True),
            ("desktop_set_value_v1", set_value, "desktop.set_value", "set_value", True, True),
            ("desktop_press_key_v1", press_key, "desktop.press_key", "press_key", True, True),
        ):
            registry.register_tool(ToolRegistration(
                definition=ToolDefinition.from_schema(name, schema),
                version="1.0.0",
                provider_ref=self.provider_ref,
                provider_version=self.provider_version,
                provider_config_digest=self.provider_config_digest,
                capability=capability,
                action=action,
                resource_kind=ResourceKind.DESKTOP,
                requires_approval=approval,
                result_retention_class="standard",
                side_effect=side_effect,
                resource_scope_required=True,
                idempotency_required=side_effect,
                max_argument_bytes=16_384,
                max_result_bytes=262_144,
                timeout_seconds=30 if side_effect else 15,
            ))

    def _observe(self, session: _DesktopSession, *, timeout: float | None = None, cancelled=None) -> dict:
        captured = self._capture(session, timeout=timeout, cancelled=cancelled)
        previous = session.current
        sequence = 1 if previous is None else previous.sequence + 1
        revision = 1 if previous is None else previous.revision + 1
        observed_at = datetime.now(timezone.utc)
        session.current = _DesktopObservation(
            sequence, revision, observed_at, captured["snapshot_hash"],
            captured["payload"], captured["element_tokens"],
        )
        return {
            **captured["payload"],
            "session_id": session.session_id,
            "execution_session_id": str(session.execution_session_id),
            "pid": session.pid,
            "window_id": session.window_id,
            "sequence": sequence,
            "revision": revision,
            "observed_at": observed_at.isoformat(),
            "observation_id": f"{session.session_id}:{sequence}",
            "snapshot_hash": captured["snapshot_hash"],
        }

    def _capture(self, session: _DesktopSession, *, timeout: float | None = None, cancelled=None, reveal_target_ref: str | None = None) -> dict:
        state = self._session_call(session, "get_window_state", {
            "pid": session.pid,
            "window_id": session.window_id,
            "session": session.driver_session,
            "include_accessibility_tree": True,
            "include_screenshot": False,
            "max_elements": self.max_elements,
            "max_depth": 8,
            "max_dimension": 2048,
            "max_image_dimension": 2048,
            "tree_format": "elements",
            "timeout_ms": 5000,
        }, timeout=timeout, cancelled=cancelled)
        if state.get("degraded") is True or state.get("truncated") is True or state.get("elements_complete") is False:
            raise CuaDesktopProviderError("Cua Driver returned a degraded or truncated accessibility snapshot")
        elements = state.get("elements")
        if not isinstance(elements, list) or not elements:
            raise CuaDesktopProviderError("Cua Driver returned no structured accessibility elements")
        reveal_field_key = None
        if reveal_target_ref is not None and session.current is not None:
            reveal_slot = next(
                (item for item in session.current.payload["elements"]
                 if item["target_ref"] == reveal_target_ref),
                None,
            )
            if reveal_slot is not None:
                reveal_field_key = (
                    reveal_slot["role"].strip().lower(),
                    reveal_slot["label"].strip().casefold(),
                )
        slots = []
        tokens = {}
        for element in elements[:self.max_elements]:
            if not isinstance(element, Mapping):
                continue
            label = str(element.get("label") or "")[:100]
            role = str(element.get("role") or "unknown")[:32]
            raw_value = str(element.get("value") or "")[:500]
            sensitive = element.get("is_password") is True or bool(
                _LABEL_SECRET.search(label) or _VALUE_SECRET.search(raw_value)
            )
            field_key = (role.strip().lower(), label.strip().casefold())
            session_redacted = (
                any(redacted_label == field_key[1] for _, redacted_label in session.redacted_fields)
                and field_key[1] != (reveal_field_key[1] if reveal_field_key is not None else None)
            )
            value_redacted = sensitive or session_redacted
            value = "[REDACTED]" if value_redacted else raw_value
            role_key = role.strip().lower()
            clickable = role_key in _CLICKABLE_ROLES
            # Linux AT-SPI reports editable GTK entries as role "text" but
            # does not expose an editable flag in get_window_state. Treat a
            # named text role as a candidate; CUA set_value performs the actual
            # EditableText/Value interface check and returns a structured refusal
            # when the underlying control is read-only.
            editable = role_key in _EDITABLE_ROLES and (role_key != "text" or bool(label.strip()))
            enabled = element.get("enabled") is not False
            token = element.get("element_token")
            valid_token = isinstance(token, str) and re.fullmatch(r"s[0-9a-f]{8}:[0-9]+", token)
            slot_ref = f"slot-{len(slots) + 1}"
            slot = {
                "target_ref": slot_ref if (clickable or editable) and enabled and not sensitive and valid_token else None,
                "role": role,
                "label": label,
                "value": value,
                "sensitive": sensitive,
                "value_redacted": value_redacted,
                "editable": editable,
                "enabled": enabled,
            }
            slots.append(slot)
            if slot["target_ref"] is not None and isinstance(token, str):
                tokens[slot_ref] = token
        if not slots:
            raise CuaDesktopProviderError("Cua Driver snapshot has no structured accessible elements")
        raw_observations = state.get("observations", [])
        if state.get("observations_truncated") is True:
            raise CuaDesktopProviderError("Cua Driver returned truncated display-only observations")
        observations = []
        if isinstance(raw_observations, list):
            for item in raw_observations[:self.max_elements]:
                if not isinstance(item, Mapping):
                    continue
                label = str(item.get("label") or "")[:100]
                role = str(item.get("role") or "unknown")[:32]
                raw_value = str(item.get("value") or "")[:500]
                sensitive = item.get("is_password") is True or bool(
                    _LABEL_SECRET.search(label) or _VALUE_SECRET.search(raw_value)
                )
                field_key = (role.strip().lower(), label.strip().casefold())
                session_redacted = (
                    any(redacted_label == field_key[1] for _, redacted_label in session.redacted_fields)
                    and field_key[1] != (reveal_field_key[1] if reveal_field_key is not None else None)
                )
                value_redacted = sensitive or session_redacted
                observations.append({
                    "role": role,
                    "label": label,
                    "value": "[REDACTED]" if value_redacted else raw_value,
                    "sensitive": sensitive,
                    "value_redacted": value_redacted,
                })
        payload = {
            "window_title": str(state.get("title") or state.get("window_title") or "")[:200],
            "elements": slots,
            "observations": observations,
        }
        digest = sha256(json.dumps(
            {"pid": session.pid, "window_id": session.window_id, **payload},
            sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        ).encode()).hexdigest()
        return {"payload": payload, "element_tokens": tokens, "snapshot_hash": digest}

    def _click(self, invocation, session: _DesktopSession, side_effect_guard):
        self._validate_binding(invocation, session)
        current = session.current
        self._check_expected(invocation, session)
        fresh = self._capture(
            session, timeout=self._remaining(invocation), cancelled=invocation.is_cancelled,
        )
        if fresh["snapshot_hash"] != current.snapshot_hash:
            raise CuaDesktopProviderError("desktop window changed after the accepted observation")
        target_ref = invocation.arguments.get("target_ref")
        slot = next((item for item in current.payload["elements"] if item["target_ref"] == target_ref), None)
        if slot is None or slot["sensitive"] or slot["role"].strip().lower() not in {
            "button", "push button", "link", "checkbox", "check box", "radio",
            "radio button", "tab", "menu item", "menuitem", "toggle button", "togglebutton",
        }:
            raise PermissionError("sensitive or non-interactive desktop elements cannot be clicked")
        token = fresh["element_tokens"].get(target_ref)
        if token is None:
            raise CuaDesktopProviderError("click target is not enabled in the current desktop snapshot")
        arguments = {
            "target": {"kind": "window", "pid": session.pid, "window_id": session.window_id},
            "delivery_mode": "background",
            "element_token": token,
            "session": session.driver_session,
            "button": "left",
            "count": 1,
        }
        with side_effect_guard():
            if invocation.is_cancelled():
                raise ToolExecutionNotDispatched("cua_click_cancelled_before_dispatch")
            result = self._call_side_effect(
                session, "click", arguments,
                timeout=self._remaining(invocation),
                cancelled=invocation.is_cancelled,
            )
            effect = result.get("effect")
            try:
                observed = self._observe(
                    session, timeout=self._remaining(invocation), cancelled=invocation.is_cancelled,
                )
            except Exception:
                raise ToolExecutionOutcomeUnknown("cua_click_readback_unavailable") from None
            verified_change = observed["snapshot_hash"] != current.snapshot_hash
            if effect != "confirmed" or not verified_change:
                raise ToolExecutionOutcomeUnknown("cua_click_effect_not_verified")
        return {
            "action": "click",
            "status": "verified",
            "driver_effect": "confirmed",
            "verified_change": True,
            "observation": observed,
            "evidence_ref": "cua-observation:" + observed["observation_id"],
        }

    def _set_value(self, invocation, session: _DesktopSession, side_effect_guard):
        self._validate_binding(invocation, session)
        current = session.current
        self._check_expected(invocation, session)
        fresh = self._capture(
            session, timeout=self._remaining(invocation), cancelled=invocation.is_cancelled,
        )
        if fresh["snapshot_hash"] != current.snapshot_hash:
            raise CuaDesktopProviderError("desktop window changed after the accepted observation")
        target_ref = invocation.arguments.get("target_ref")
        slot = next((item for item in current.payload["elements"] if item["target_ref"] == target_ref), None)
        if (
            slot is None or slot["sensitive"] or not slot["editable"]
            or not slot["enabled"]
        ):
            raise PermissionError("desktop value can only be set on enabled, non-sensitive editable fields")
        token = fresh["element_tokens"].get(target_ref)
        if token is None:
            raise CuaDesktopProviderError("editable target is not enabled in the current desktop snapshot")
        value = invocation.arguments.get("value")
        if not isinstance(value, str) or len(value) > 4096 or "\x00" in value:
            raise ValueError("desktop value must be a string of at most 4096 characters without NUL")
        field_key = (slot["role"].strip().lower(), slot["label"].strip().casefold())
        arguments = {
            "pid": session.pid,
            "element_token": token,
            "session": session.driver_session,
            "value": value,
        }
        with side_effect_guard():
            if invocation.is_cancelled():
                raise ToolExecutionNotDispatched("cua_set_value_cancelled_before_dispatch")
            try:
                result = self._call_side_effect(
                    session, "set_value", arguments,
                    timeout=self._remaining(invocation),
                    cancelled=invocation.is_cancelled,
                )
                effect = result.get("effect")
                after = self._capture(
                    session,
                    timeout=self._remaining(invocation),
                    cancelled=invocation.is_cancelled,
                    reveal_target_ref=target_ref,
                )
                after_slot = next(
                    (item for item in after["payload"]["elements"] if item["target_ref"] == target_ref),
                    None,
                )
                verified = (
                    effect == "confirmed"
                    and after_slot is not None
                    and after_slot["value"] == value
                )
                if after_slot is not None:
                    field_key = (
                        after_slot["role"].strip().lower(),
                        after_slot["label"].strip().casefold(),
                    )
            except (ToolExecutionNotDispatched, ToolExecutionOutcomeUnknown):
                session.redacted_fields.add(field_key)
                with suppress(Exception):
                    self._observe(session, timeout=self._remaining(invocation), cancelled=invocation.is_cancelled)
                raise
            except Exception:
                # The remote call may have crossed the side-effect boundary even
                # when its response is missing. Never persist a possible field value.
                session.redacted_fields.add(field_key)
                with suppress(Exception):
                    self._observe(session, timeout=self._remaining(invocation), cancelled=invocation.is_cancelled)
                raise ToolExecutionOutcomeUnknown(
                    "cua_set_value_readback_unavailable"
                ) from None
            session.redacted_fields.add(field_key)
            try:
                observed = self._observe(
                    session, timeout=self._remaining(invocation), cancelled=invocation.is_cancelled,
                )
            except Exception:
                raise ToolExecutionOutcomeUnknown(
                    "cua_set_value_readback_unavailable"
                ) from None
            if not verified:
                raise ToolExecutionOutcomeUnknown("cua_set_value_effect_not_verified")
        return {
            "action": "set_value",
            "status": "verified",
            "driver_effect": "confirmed",
            "verified_value": True,
            "value_length": len(value),
            "target_ref": target_ref,
            "observation": observed,
            "evidence_ref": "cua-observation:" + observed["observation_id"],
        }

    def _press_key(self, invocation, session: _DesktopSession, side_effect_guard):
        self._validate_binding(invocation, session)
        current = session.current
        self._check_expected(invocation, session)
        fresh = self._capture(
            session, timeout=self._remaining(invocation), cancelled=invocation.is_cancelled,
        )
        if fresh["snapshot_hash"] != current.snapshot_hash:
            raise CuaDesktopProviderError("desktop window changed after the accepted observation")
        target_ref = invocation.arguments.get("target_ref")
        slot = next((item for item in current.payload["elements"] if item["target_ref"] == target_ref), None)
        if slot is None or slot["sensitive"] or not slot["enabled"]:
            raise PermissionError("desktop key input requires an enabled, non-sensitive target element")
        token = fresh["element_tokens"].get(target_ref)
        if token is None:
            raise CuaDesktopProviderError("key target is not enabled in the current desktop snapshot")
        key = invocation.arguments.get("key")
        if not isinstance(key, str) or not _KEY_NAME_PATTERN.fullmatch(key):
            raise ValueError("desktop key is outside the bounded key vocabulary")
        raw_modifiers = invocation.arguments.get("modifiers", ())
        if (
            not isinstance(raw_modifiers, (list, tuple))
            or len(raw_modifiers) > 2
            or len(set(raw_modifiers)) != len(raw_modifiers)
        ):
            raise ValueError("desktop key modifiers must be a unique bounded sequence")
        modifiers = tuple(raw_modifiers)
        if any(modifier not in {"primary", "shift"} for modifier in modifiers):
            raise ValueError("only primary and shift modifiers are allowed")
        lowered_key = key.lower()
        modifier_set = set(modifiers)
        if (
            ("primary" in modifier_set and lowered_key in {"q", "w"})
            or (lowered_key == "escape" and modifier_set == {"primary", "shift"})
        ):
            raise PermissionError("application or operating-system exit shortcuts are not exposed")
        remote_modifiers = [
            ("cmd" if platform.system() == "Darwin" else "ctrl") if item == "primary" else "shift"
            for item in modifiers
        ]
        arguments = {
            "pid": session.pid,
            "element_token": token,
            "session": session.driver_session,
            "scope": "window",
            "delivery_mode": "background",
            "key": key,
            "modifiers": remote_modifiers,
        }
        field_key = (slot["role"].strip().lower(), slot["label"].strip().casefold())
        redact_target_value = slot["editable"]
        with side_effect_guard():
            if invocation.is_cancelled():
                raise ToolExecutionNotDispatched("cua_press_key_cancelled_before_dispatch")
            try:
                result = self._call_side_effect(
                    session, "press_key", arguments,
                    timeout=self._remaining(invocation),
                    cancelled=invocation.is_cancelled,
                )
                effect = result.get("effect")
                after = self._capture(
                    session,
                    timeout=self._remaining(invocation),
                    cancelled=invocation.is_cancelled,
                    reveal_target_ref=target_ref if redact_target_value else None,
                )
                if redact_target_value:
                    after_slot = next(
                        (item for item in after["payload"]["elements"] if item["target_ref"] == target_ref),
                        None,
                    )
                    if after_slot is not None:
                        field_key = (
                            after_slot["role"].strip().lower(),
                            after_slot["label"].strip().casefold(),
                        )
                    session.redacted_fields.add(field_key)
                observed = self._observe(
                    session, timeout=self._remaining(invocation), cancelled=invocation.is_cancelled,
                )
            except (ToolExecutionNotDispatched, ToolExecutionOutcomeUnknown):
                if redact_target_value:
                    session.redacted_fields.add(field_key)
                    with suppress(Exception):
                        self._observe(session, timeout=self._remaining(invocation), cancelled=invocation.is_cancelled)
                raise
            except Exception:
                if redact_target_value:
                    session.redacted_fields.add(field_key)
                    with suppress(Exception):
                        self._observe(session, timeout=self._remaining(invocation), cancelled=invocation.is_cancelled)
                raise ToolExecutionOutcomeUnknown(
                    "cua_press_key_readback_unavailable"
                ) from None
            if effect != "confirmed":
                raise ToolExecutionOutcomeUnknown("cua_press_key_effect_not_confirmed")
        return {
            "action": "press_key",
            "status": "dispatched",
            "driver_effect": "confirmed",
            "key": key,
            "modifiers": list(modifiers),
            "observation": observed,
            "evidence_ref": "cua-observation:" + observed["observation_id"],
        }

    def _validate_binding(self, invocation, session: _DesktopSession) -> None:
        current = session.current
        if current is None:
            raise CuaDesktopProviderError("desktop session has no accepted observation")
        if (
            invocation.observation_id != f"{session.session_id}:{current.sequence}"
            or invocation.observation_version != current.revision
            or invocation.observed_at is None
            or invocation.observed_at.astimezone(timezone.utc) != current.observed_at
        ):
            raise CuaDesktopProviderError("trusted Task context is not bound to the current desktop observation")

    @staticmethod
    def _check_expected(invocation, session: _DesktopSession) -> None:
        current = session.current
        if (
            invocation.arguments.get("expected_revision") != current.revision
            or invocation.arguments.get("expected_snapshot_hash") != current.snapshot_hash
        ):
            raise CuaDesktopProviderError("desktop request does not match the current window observation")

    @staticmethod
    def _remaining(invocation) -> float:
        remaining = (invocation.deadline_at - datetime.now(timezone.utc)).total_seconds()
        if remaining <= 0 or invocation.is_cancelled():
            raise TimeoutError("desktop operation deadline expired or was cancelled")
        return remaining

    def _get_session(self, arguments) -> _DesktopSession:
        session_id = arguments.get("session_id")
        if not isinstance(session_id, str):
            raise ValueError("session_id is required")
        session = self._sessions.get(session_id)
        if session is None:
            raise CuaDesktopProviderError("desktop session is not registered")
        return session
