"""Cua Driver desktop automation exposed through Age New's guarded ToolProvider."""
from __future__ import annotations

import asyncio
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
import re
import tempfile
from threading import Event, RLock, Thread
from uuid import uuid4

from age_new.domain.ids import ExecutionSessionId, ResourceId
from age_new.domain.resource_leases import ResourceKind
from age_new.model_registry import ToolDefinition
from age_new.tool_registry import ToolRegistration, ToolRegistry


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


class CuaDriverUnavailable(RuntimeError):
    """The optional Cua Driver SDK or its native runtime is unavailable."""


class DesktopSessionError(RuntimeError):
    """The desktop session is missing, stale, or no longer usable."""


@dataclass(frozen=True, slots=True)
class DesktopAppScope:
    """One host-approved application identity admitted by the Cua capability manifest."""

    executable: str | None = None
    bundle_id: str | None = None

    def __post_init__(self) -> None:
        if (self.executable is None) == (self.bundle_id is None):
            raise ValueError("exactly one executable path or macOS bundle_id is required")
        if self.executable is not None:
            if not isinstance(self.executable, str) or not os.path.isabs(self.executable):
                raise ValueError("application executable must be an absolute path")
            canonical = os.path.realpath(self.executable)
            if not os.path.isfile(canonical):
                raise ValueError("application executable must exist as a file")
            object.__setattr__(self, "executable", canonical)
        if self.bundle_id is not None and (
            not isinstance(self.bundle_id, str)
            or not re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", self.bundle_id)
        ):
            raise ValueError("bundle_id must be a canonical reverse-DNS identifier")

    def manifest_entry(self) -> dict[str, str]:
        if self.executable is not None:
            return {"executable": self.executable}
        return {"bundle_id": self.bundle_id}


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
    closed: bool = False


class _AsyncDriverRuntime:
    """Own one Cua SDK instance on a dedicated event loop and thread."""

    def __init__(self, driver_factory) -> None:
        self._closed = False
        self._loop = asyncio.new_event_loop()
        self._ready = Event()
        self._thread = Thread(target=self._serve, name="age-new-cua-driver", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=5):
            raise CuaDriverUnavailable("Cua Driver event loop did not start")
        async def create():
            return driver_factory()
        self._lock = RLock()
        try:
            self.driver = self.run(create(), timeout=30)
        except Exception:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=5)
            self._loop.close()
            raise

    def _serve(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._ready.set()
        self._loop.run_forever()

    def run(self, awaitable, *, timeout: float):
        if self._closed:
            raise CuaDriverUnavailable("Cua Driver runtime is closed")
        future = asyncio.run_coroutine_threadsafe(awaitable, self._loop)
        try:
            return future.result(timeout=max(0.1, timeout))
        except FutureTimeout:
            future.cancel()
            raise TimeoutError("Cua Driver operation exceeded its deadline") from None

    def close(self) -> None:
        with self._lock:
            if getattr(self, "_closed", False):
                return
            self._closed = True
        try:
            future = asyncio.run_coroutine_threadsafe(self.driver.shutdown(), self._loop)
            future.result(timeout=10)
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=5)
            if self._thread.is_alive():
                raise CuaDriverUnavailable("Cua Driver event loop did not stop")
            self._loop.close()


class CuaDriverDesktopProvider:
    """Desktop window inspection and approved accessibility-token clicks."""

    provider_ref = "age-new.cua-driver-desktop"
    provider_version = "1.0.0"
    resource_kind = ResourceKind.DESKTOP

    def __init__(
        self, *, allowed_apps: tuple[DesktopAppScope, ...],
        action_timeout_seconds: float = 15.0, max_elements: int = 40,
        desktop_id: str = "local",
    ) -> None:
        if isinstance(action_timeout_seconds, bool) or not isinstance(action_timeout_seconds, (int, float)) or not 1 <= action_timeout_seconds <= 60:
            raise ValueError("action_timeout_seconds must be between 1 and 60")
        if isinstance(max_elements, bool) or not isinstance(max_elements, int) or not 1 <= max_elements <= 40:
            raise ValueError("max_elements must be between 1 and 40")
        if not isinstance(desktop_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", desktop_id):
            raise ValueError("desktop_id must be a bounded canonical host identifier")
        if not isinstance(allowed_apps, tuple) or not allowed_apps or any(
            not isinstance(item, DesktopAppScope) for item in allowed_apps
        ):
            raise ValueError("allowed_apps must be a non-empty tuple of DesktopAppScope values")
        if len({json.dumps(item.manifest_entry(), sort_keys=True) for item in allowed_apps}) != len(allowed_apps):
            raise ValueError("allowed_apps must not contain duplicate application identities")
        self.allowed_apps = allowed_apps
        self.action_timeout_seconds = float(action_timeout_seconds)
        self.max_elements = max_elements
        self.desktop_id = desktop_id
        self._desktop_resource_id = ResourceId("cua-desktop:" + desktop_id)
        self.provider_config_digest = sha256(json.dumps({
            "sdk": "cua-driver==0.79.3",
            "action_timeout_seconds": self.action_timeout_seconds,
            "max_elements": max_elements,
            "desktop_id": desktop_id,
            "allowed_apps": [item.manifest_entry() for item in allowed_apps],
            "provider_version": self.provider_version,
        }, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self._lock = RLock()
        self._runtime: _AsyncDriverRuntime | None = None
        self._sessions: dict[str, _DesktopSession] = {}
        self._discovered_windows: set[tuple[int, int]] = set()
        self._manifest_path: str | None = None
        self._closed = False
        self._sdk = None

    def _load_sdk(self):
        if self._sdk is not None:
            return self._sdk
        try:
            import cua_driver
            from cua_driver import (
                ActionTarget, ClickButton, ClickInput, ClickPosition, CuaDriver,
                ConfiguredDriverOptions, EndSessionInput, GetWindowStateInput,
                InputDeliveryMode, ListWindowsInput, RuntimeAuthorizationOptions,
                SessionPermissionMode, StartSessionInput,
            )
        except ImportError as error:
            raise CuaDriverUnavailable("install the optional cua-driver==0.79.3 extra") from error
        self._sdk = {
            "module": cua_driver, "ActionTarget": ActionTarget, "ClickButton": ClickButton,
            "ClickInput": ClickInput, "ClickPosition": ClickPosition, "CuaDriver": CuaDriver,
            "ConfiguredDriverOptions": ConfiguredDriverOptions,
            "EndSessionInput": EndSessionInput, "GetWindowStateInput": GetWindowStateInput,
            "InputDeliveryMode": InputDeliveryMode, "ListWindowsInput": ListWindowsInput,
            "RuntimeAuthorizationOptions": RuntimeAuthorizationOptions,
            "SessionPermissionMode": SessionPermissionMode, "StartSessionInput": StartSessionInput,
        }
        return self._sdk

    def _write_capability_manifest(self) -> str:
        lines = [
            "version: 3",
            "expires_after: 1h",
            "idle_timeout: 15m",
            "allow:",
            "  tools:",
            "    - start_session",
            "    - end_session",
            "    - list_windows",
            "    - get_window_state",
            "    - click",
            "resources:",
            "  apps:",
        ]
        for app in self.allowed_apps:
            entry = app.manifest_entry()
            key, value = next(iter(entry.items()))
            lines.append(f"    - {key}: {json.dumps(value)}")
            lines.append("      windows: all")
        lines.extend(["  desktop:", "    display: false", ""])
        descriptor, path = tempfile.mkstemp(prefix="age-new-cua-", suffix=".yaml")
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write("\n".join(lines))
        except Exception:
            try:
                os.close(descriptor)
            except OSError:
                pass
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            raise
        self._manifest_path = path
        return path

    def _remove_capability_manifest(self) -> None:
        path = self._manifest_path
        self._manifest_path = None
        if path is not None:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass

    def _ensure_runtime(self) -> _AsyncDriverRuntime:
        with self._lock:
            if self._closed:
                raise CuaDriverUnavailable("provider is closed")
            if self._runtime is None:
                sdk = self._load_sdk()
                manifest_path = self._write_capability_manifest()
                mode = sdk["SessionPermissionMode"].BOUNDED
                authorization = sdk["RuntimeAuthorizationOptions"](
                    allowed_modes=[mode],
                    compatibility_mode=mode,
                    compatibility_capability_manifest_path=None,
                    compatibility_bounded_manifest_path=manifest_path,
                    unrestricted_acknowledged=False,
                    max_session_ttl_seconds=3600,
                    max_idle_ttl_seconds=900,
                )
                options = sdk["ConfiguredDriverOptions"](
                    claude_code_compatibility=False,
                    authorization=authorization,
                )
                try:
                    self._runtime = _AsyncDriverRuntime(
                        lambda: sdk["CuaDriver"].create_configured(options),
                    )
                except Exception:
                    self._remove_capability_manifest()
                    raise
            return self._runtime

    def discover_windows(self, pid: int) -> list[dict[str, object]]:
        """Trusted host-side discovery; model tools cannot select arbitrary processes."""
        if isinstance(pid, bool) or not isinstance(pid, int) or pid < 1:
            raise ValueError("pid must be a positive process identifier")
        runtime = self._ensure_runtime()
        sdk = self._load_sdk()
        result = runtime.run(
            runtime.driver.list_windows(sdk["ListWindowsInput"](pid=pid, on_screen_only=True)),
            timeout=self.action_timeout_seconds,
        )
        windows = []
        with self._lock:
            self._discovered_windows = {item for item in self._discovered_windows if item[0] != pid}
            for item in (result.windows or []):
                window_id = getattr(item, "window_id", None)
                if isinstance(window_id, int) and not isinstance(window_id, bool) and window_id > 0:
                    self._discovered_windows.add((pid, window_id))
                    windows.append({"window_id": window_id, "title": str(getattr(item, "title", "") or "")[:200]})
        return windows

    def open_session(
        self,
        execution_session_id: ExecutionSessionId,
        *,
        pid: int,
        window_id: int,
        session_id: str | None = None,
    ) -> str:
        if not isinstance(execution_session_id, ExecutionSessionId):
            raise TypeError("execution_session_id must be ExecutionSessionId")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid < 1:
            raise ValueError("pid must be a positive process identifier")
        if isinstance(window_id, bool) or not isinstance(window_id, int) or window_id < 1:
            raise ValueError("window_id must be a positive integer returned by Cua Driver discovery")
        session_id = session_id or uuid4().hex
        if not isinstance(session_id, str) or not re.fullmatch(r"[a-f0-9]{32}", session_id):
            raise ValueError("session_id must be a 32-character lowercase hex identifier")
        with self._lock:
            if self._closed or session_id in self._sessions:
                raise ValueError("provider is closed or session_id is already registered")
            if (pid, window_id) not in self._discovered_windows:
                raise PermissionError("PID/window must come from current host-side Cua Driver discovery")
        runtime = self._ensure_runtime()
        sdk = self._load_sdk()
        driver_session = "age-new-" + session_id
        runtime.run(
            runtime.driver.start_session(sdk["StartSessionInput"](
                session=driver_session, capture_scope=None, cursor_theme=None,
                cursor_motion=None, cursor_badge=None,
            )),
            timeout=self.action_timeout_seconds,
        )
        session = _DesktopSession(
            session_id, execution_session_id, pid, window_id, driver_session,
            self._desktop_resource_id,
        )
        with self._lock:
            self._sessions[session_id] = session
        return session_id

    def close_session(self, session_id: str) -> None:
        with self._lock:
            session = self._sessions.pop(session_id, None)
            if session is not None:
                session.closed = True
        if session is not None and self._runtime is not None:
            sdk = self._load_sdk()
            self._runtime.run(
                self._runtime.driver.end_session(sdk["EndSessionInput"](session=session.driver_session)),
                timeout=self.action_timeout_seconds,
            )

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            sessions = tuple(self._sessions.values())
            self._sessions.clear()
            for session in sessions:
                session.closed = True
            runtime = self._runtime
            self._runtime = None
        try:
            if runtime is not None:
                sdk = self._load_sdk()
                try:
                    for session in sessions:
                        runtime.run(
                            runtime.driver.end_session(sdk["EndSessionInput"](session=session.driver_session)),
                            timeout=self.action_timeout_seconds,
                        )
                finally:
                    runtime.close()
        finally:
            self._remove_capability_manifest()

    def resource_id(self, arguments) -> ResourceId:
        return self._get_session(arguments).resource_id

    def execute(self, invocation, *, before_side_effect, side_effect_guard):
        session = self._get_session(invocation.arguments)
        if invocation.execution_session_id != str(session.execution_session_id):
            raise PermissionError("desktop session belongs to another execution session")
        if invocation.resource_id != str(session.resource_id):
            raise PermissionError("desktop invocation resource does not match its session")
        if session.closed:
            raise DesktopSessionError("desktop session is closed")
        if invocation.tool_name == "desktop_inspect_v1":
            with side_effect_guard():
                return self._observe(session, timeout=self._remaining(invocation))
        if invocation.tool_name == "desktop_click_v1":
            return self._click(invocation, session, side_effect_guard)
        raise ValueError("unsupported Cua Driver tool")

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
        for name, schema, capability, action, side_effect, approval in (
            ("desktop_inspect_v1", inspect, "desktop.inspect", "inspect", False, False),
            ("desktop_click_v1", click, "desktop.click", "click", True, True),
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

    def _click(self, invocation, session: _DesktopSession, side_effect_guard):
        self._validate_binding(invocation, session)
        current = session.current
        self._check_expected(invocation, session)
        fresh = self._capture(session, timeout=self._remaining(invocation))
        if fresh["snapshot_hash"] != current.snapshot_hash:
            raise DesktopSessionError("desktop window changed after the accepted observation")
        target_ref = invocation.arguments.get("target_ref")
        slot = next((item for item in current.payload["elements"] if item["target_ref"] == target_ref), None)
        if slot is None or slot["sensitive"]:
            raise PermissionError("sensitive or unknown desktop elements cannot be clicked")
        if slot["role"].strip().lower() not in {
            "button", "push button", "link", "checkbox", "check box", "radio",
            "radio button", "tab", "menu item", "menuitem", "toggle button",
        }:
            raise PermissionError("desktop click requires a recognized interactive accessibility role")
        token = fresh["element_tokens"].get(target_ref)
        if token is None:
            raise DesktopSessionError("click target is not present in the current desktop observation")
        sdk = self._load_sdk()
        with side_effect_guard():
            if invocation.is_cancelled():
                raise TimeoutError("desktop operation was cancelled before input delivery")
            action_result = self._runtime.run(
                self._runtime.driver.click(sdk["ClickInput"](
                    target=sdk["ActionTarget"].WINDOW(pid=session.pid, window_id=session.window_id),
                    position=sdk["ClickPosition"].ELEMENT(element_token=token),
                    delivery_mode=sdk["InputDeliveryMode"].BACKGROUND,
                    session=session.driver_session,
                    button=sdk["ClickButton"].LEFT,
                    count=1,
                )),
                timeout=self._remaining(invocation),
            )
        effect = getattr(action_result, "effect", None)
        if str(effect).lower().endswith("refused"):
            raise PermissionError("Cua Driver refused the desktop action")
        if invocation.is_cancelled():
            raise TimeoutError("desktop operation was cancelled after input delivery")
        observed = self._observe(session, timeout=self._remaining(invocation))
        return {
            "action": "click",
            "status": "delivered",
            "driver_effect": str(effect) if effect is not None else "unreported",
            "verified_change": observed["snapshot_hash"] != current.snapshot_hash,
            "observation": observed,
            "evidence_ref": "cua-observation:" + observed["observation_id"],
        }

    def _observe(self, session: _DesktopSession, *, timeout: float | None = None) -> dict:
        captured = self._capture(session, timeout=timeout)
        previous = session.current
        sequence = 1 if previous is None else previous.sequence + 1
        revision = 1 if previous is None else previous.revision + 1
        observed_at = datetime.now(timezone.utc)
        observation = _DesktopObservation(
            sequence, revision, observed_at, captured["snapshot_hash"],
            captured["payload"], captured["element_tokens"],
        )
        session.current = observation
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

    def _capture(self, session: _DesktopSession, *, timeout: float | None = None) -> dict:
        sdk = self._load_sdk()
        state = self._runtime.run(
            self._runtime.driver.get_window_state(sdk["GetWindowStateInput"](
                pid=session.pid, window_id=session.window_id, session=session.driver_session,
                query=None, include_accessibility_tree=True, include_screenshot=False,
                screenshot_out_file=None, max_elements=self.max_elements, max_depth=8,
                max_dimension=None, max_image_dimension=None,
            )),
            timeout=min(self.action_timeout_seconds, timeout or self.action_timeout_seconds),
        )
        if getattr(state, "is_error", False) or getattr(state, "degraded", False) or getattr(state, "truncated", False):
            raise DesktopSessionError("Cua Driver returned an error, degraded or truncated window observation")
        elements = list(getattr(state, "elements", None) or [])
        if not elements:
            raise DesktopSessionError("Cua Driver returned no accessible elements for the selected window")
        slots = []
        tokens = {}
        for element in elements[:self.max_elements]:
            token = getattr(element, "element_token", None)
            label = str(getattr(element, "label", "") or "")[:100]
            if not isinstance(token, str) or not token or not label:
                continue
            raw_value = str(getattr(element, "value", "") or "")[:1000]
            sensitive = bool(_LABEL_SECRET.search(label) or _VALUE_SECRET.search(raw_value))
            value = "[REDACTED]" if sensitive else raw_value
            slot_ref = f"slot-{len(slots) + 1}"
            slots.append({
                "target_ref": slot_ref,
                "role": str(getattr(element, "role", "") or "unknown")[:32],
                "label": label,
                "value": value,
                "sensitive": sensitive,
            })
            tokens[slot_ref] = token
        if not slots:
            raise DesktopSessionError("Cua Driver window has no usable accessible element tokens")
        payload = {
            "window_title": str(getattr(state, "title", "") or "")[:200],
            "elements": slots,
        }
        digest_payload = {
            "pid": session.pid, "window_id": session.window_id,
            "window_title": payload["window_title"], "elements": slots,
        }
        snapshot_hash = sha256(json.dumps(
            digest_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        ).encode()).hexdigest()
        return {"payload": payload, "element_tokens": tokens, "snapshot_hash": snapshot_hash}

    def _validate_binding(self, invocation, session: _DesktopSession) -> None:
        current = session.current
        if current is None:
            raise DesktopSessionError("desktop session has no accepted observation")
        if (
            invocation.observation_id != f"{session.session_id}:{current.sequence}"
            or invocation.observation_version != current.revision
            or invocation.observed_at is None
            or invocation.observed_at.astimezone(timezone.utc) != current.observed_at
        ):
            raise DesktopSessionError("trusted Task context is not bound to the current desktop observation")

    @staticmethod
    def _check_expected(invocation, session: _DesktopSession) -> None:
        current = session.current
        if (
            invocation.arguments.get("expected_revision") != current.revision
            or invocation.arguments.get("expected_snapshot_hash") != current.snapshot_hash
        ):
            raise DesktopSessionError("desktop request does not match the current window observation")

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
        with self._lock:
            session = self._sessions.get(session_id)
        if session is None:
            raise DesktopSessionError("desktop session is not registered")
        return session
