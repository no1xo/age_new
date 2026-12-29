"""Isolated Playwright browser sessions exposed through Age New's guarded ToolProvider path.

The adapter never attaches to a user-owned Chrome process. Each session owns a fresh
browser context and one page; navigation is restricted to an explicit origin allowlist.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
from threading import RLock
from urllib.parse import urlsplit

from age_new.browser_bridge import (
    BrowserObservation, BrowserObservationReason, BrowserOrigin, BrowserSessionState,
    BrowserSlot, BrowserSlotKind,
)
from age_new.domain.ids import (
    BrowserActionId, BrowserSessionId, ExecutionSessionId, PageId, ResourceId, TabId,
)
from age_new.domain.resource_leases import ResourceKind
from age_new.model_registry import ToolDefinition
from age_new.tool_artifacts import ToolArtifactOutput, ToolResultWithArtifacts
from age_new.tool_registry import ToolRegistration, ToolRegistry


class PlaywrightBrowserError(RuntimeError):
    """Base error for the isolated Playwright adapter."""


class PlaywrightUnavailable(PlaywrightBrowserError):
    """The optional Playwright dependency or browser binary is unavailable."""


class BrowserSessionNotFound(PlaywrightBrowserError):
    """The requested session is not owned by this provider instance."""


class BrowserObservationMismatch(PlaywrightBrowserError):
    """The trusted Task observation binding does not match the current page."""


@dataclass(slots=True)
class _BrowserSession:
    session_id: BrowserSessionId
    tab_id: TabId
    execution_session_id: ExecutionSessionId
    resource_id: ResourceId
    context: object
    page: object
    state: BrowserSessionState
    page_id: PageId
    sequence: int = 0
    observed_raw_url: str | None = None
    navigation_origin: str | None = None
    unavailable_reason: str | None = None
    download_authorized: bool = False
    download_events: int = 0


class PlaywrightBrowserProvider:
    """ToolProvider with isolated contexts, allowlisted navigation and fresh observations."""

    provider_ref = "age-new.playwright-browser"
    provider_version = "1.0.0"
    resource_kind = ResourceKind.BROWSER_TAB

    def __init__(
        self,
        *,
        allowed_origins: tuple[str, ...] | list[str],
        headless: bool = True,
        action_timeout_ms: int = 10_000,
    ) -> None:
        if type(headless) is not bool:
            raise TypeError("headless must be bool")
        if isinstance(action_timeout_ms, bool) or not isinstance(action_timeout_ms, int) or not 100 <= action_timeout_ms <= 60_000:
            raise ValueError("action_timeout_ms must be between 100 and 60000")
        origins = tuple(sorted({BrowserOrigin(value).value for value in allowed_origins}))
        if not origins:
            raise ValueError("at least one explicit browser origin must be allowlisted")
        self.allowed_origins = frozenset(origins)
        self.headless = headless
        self.action_timeout_ms = action_timeout_ms
        manifest = json.dumps({
            "allowed_origins": origins,
            "headless": headless,
            "action_timeout_ms": action_timeout_ms,
            "provider_version": self.provider_version,
        }, sort_keys=True, separators=(",", ":"))
        self.provider_config_digest = sha256(manifest.encode("utf-8")).hexdigest()
        self._lock = RLock()
        # Resource identity is scoped to this provider process incarnation. A
        # restarted provider must never inherit a prior process resource lease,
        # even if a caller supplies the same BrowserSessionId again.
        self._runtime_id = BrowserSessionId.new()
        self._playwright = None
        self._browser = None
        self._sessions: dict[str, _BrowserSession] = {}
        self._closed = False

    def open_session(
        self,
        tab_id: TabId,
        execution_session_id: ExecutionSessionId,
        *,
        session_id: BrowserSessionId | None = None,
    ) -> BrowserSessionId:
        """Create one fresh isolated context; the caller must acquire its resource lease."""
        if not isinstance(tab_id, TabId) or not isinstance(execution_session_id, ExecutionSessionId):
            raise TypeError("tab_id and execution_session_id must be typed IDs")
        session_id = session_id or BrowserSessionId.new()
        if not isinstance(session_id, BrowserSessionId):
            raise TypeError("session_id must be BrowserSessionId")
        with self._lock:
            if self._closed:
                raise PlaywrightBrowserError("provider is closed")
            if str(session_id) in self._sessions:
                raise ValueError("browser session ID is already registered")
            self._ensure_browser()
            context = self._browser.new_context(
                accept_downloads=True,
                service_workers="block",
            )
            context.set_default_timeout(self.action_timeout_ms)
            page = context.new_page()
            session = _BrowserSession(
                session_id=session_id,
                tab_id=tab_id,
                execution_session_id=execution_session_id,
                resource_id=ResourceId("playwright-browser:" + str(self._runtime_id) + ":" + str(session_id)),
                context=context,
                page=page,
                state=BrowserSessionState(session_id, tab_id),
                page_id=PageId.new(),
            )
            context.route("**/*", lambda route: self._route_request(route, session))
            page.on("framenavigated", lambda frame: self._on_navigation(session, frame))
            page.on("close", lambda: self._mark_session_unavailable(session, "page_closed"))
            page.on("crash", lambda: self._mark_session_unavailable(session, "page_crashed"))
            page.on("download", lambda download: self._on_download(session, download))
            page.on("popup", lambda popup: popup.close())
            self._sessions[str(session_id)] = session
            return session_id

    def close_session(self, session_id: BrowserSessionId) -> None:
        if not isinstance(session_id, BrowserSessionId):
            raise TypeError("session_id must be BrowserSessionId")
        with self._lock:
            session = self._sessions.pop(str(session_id), None)
        if session is not None:
            session.state.close()
            session.context.close()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            sessions = tuple(self._sessions.values())
            self._sessions.clear()
            browser, playwright = self._browser, self._playwright
            self._browser = self._playwright = None
        for session in sessions:
            session.state.close()
            try:
                session.context.close()
            except Exception:
                pass
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        if playwright is not None:
            playwright.stop()

    def resource_id(self, arguments) -> ResourceId:
        session = self._get_session(arguments)
        return session.resource_id

    def execute(self, invocation, *, before_side_effect, side_effect_guard):
        session = self._get_session(invocation.arguments)
        if invocation.execution_session_id != str(session.execution_session_id):
            raise PermissionError("browser session belongs to another execution session")
        if invocation.resource_id != str(session.resource_id):
            raise PermissionError("browser invocation resource does not match the registered session")
        self._ensure_session_healthy(session)
        tool_name = invocation.tool_name
        if tool_name == "browser_navigate_v1":
            self._validate_current_binding(invocation, session, required=False)
            target = self._validate_url(invocation.arguments.get("url"))
            target_origin = BrowserOrigin.from_url(target).value
            if target_origin not in self.allowed_origins:
                raise PermissionError("navigation origin is not in the adapter allowlist")
            current = session.state.current_observation
            if current is not None:
                if (
                    invocation.arguments.get("expected_revision") != current.revision
                    or invocation.arguments.get("expected_snapshot_hash") != current.snapshot_hash
                ):
                    raise BrowserObservationMismatch("navigation request does not match the current page revision")
                if target_origin != current.origin.value:
                    raise PermissionError("cross-origin navigation requires a separately authorized session")
            elif any(
                key in invocation.arguments
                for key in ("expected_revision", "expected_snapshot_hash")
            ):
                raise BrowserObservationMismatch("initial navigation cannot claim an earlier observation")
            session.navigation_origin = target_origin
            try:
                with side_effect_guard():
                    self._check_live(invocation)
                    session.page.goto(
                        target,
                        wait_until="domcontentloaded",
                        timeout=self._remaining_ms(invocation),
                    )
            finally:
                session.navigation_origin = None
            with side_effect_guard():
                self._check_live(invocation)
                return self._observe(session)
        if tool_name == "browser_screenshot_v1":
            return self._execute_screenshot(
                invocation, session, side_effect_guard=side_effect_guard,
            )
        if tool_name == "browser_download_v1":
            return self._execute_download(
                invocation, session, side_effect_guard=side_effect_guard,
            )
        if tool_name == "browser_inspect_v1":
            self._validate_current_binding(invocation, session, required=True)
            current = session.state.current_observation
            if (
                invocation.arguments.get("expected_revision") != current.revision
                or invocation.arguments.get("expected_snapshot_hash") != current.snapshot_hash
            ):
                raise BrowserObservationMismatch("inspect request does not match the current page revision")
            with side_effect_guard():
                self._check_live(invocation)
                return self._observe(session)
        if tool_name in {"browser_click_v1", "browser_fill_v1", "browser_submit_v1"}:
            return self._execute_action(
                invocation, session, side_effect_guard=side_effect_guard,
                action=tool_name.removeprefix("browser_").removesuffix("_v1"),
            )
        raise ValueError("unsupported Playwright browser tool")

    def register_tools(self, registry: ToolRegistry) -> None:
        """Register bounded navigation, inspection and freshness-bound page actions."""
        registry.register_provider(self)
        common = {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "minLength": 1, "maxLength": 128},
            },
            "required": ["session_id"],
            "additionalProperties": False,
        }
        navigate = json.loads(json.dumps(common))
        navigate["properties"].update({
            "url": {"type": "string", "minLength": 8, "maxLength": 2048},
            "expected_revision": {"type": "integer", "minimum": 1},
            "expected_snapshot_hash": {"type": "string", "minLength": 64, "maxLength": 64},
        })
        navigate["required"].append("url")
        inspect = json.loads(json.dumps(common))
        inspect["properties"].update({
            "expected_revision": {"type": "integer", "minimum": 1},
            "expected_snapshot_hash": {"type": "string", "minLength": 64, "maxLength": 64},
        })
        inspect["required"].extend(["expected_revision", "expected_snapshot_hash"])
        screenshot = json.loads(json.dumps(common))
        screenshot["properties"].update({
            "expected_revision": {"type": "integer", "minimum": 1},
            "expected_snapshot_hash": {"type": "string", "minLength": 64, "maxLength": 64},
        })
        screenshot["required"].extend(["expected_revision", "expected_snapshot_hash"])
        action_common = json.loads(json.dumps(common))
        action_common["properties"].update({
            "expected_revision": {"type": "integer", "minimum": 1},
            "expected_snapshot_hash": {"type": "string", "minLength": 64, "maxLength": 64},
            "target_ref": {"type": "string", "minLength": 6, "maxLength": 16},
        })
        action_common["required"].extend(["expected_revision", "expected_snapshot_hash", "target_ref"])
        download = json.loads(json.dumps(action_common))
        click = json.loads(json.dumps(action_common))
        fill = json.loads(json.dumps(action_common))
        fill["properties"]["value"] = {"type": "string", "maxLength": 8192}
        fill["required"].append("value")
        submit = json.loads(json.dumps(action_common))
        for name, schema, capability, action, side_effect, requires_approval, timeout in (
            ("browser_navigate_v1", navigate, "browser.navigate", "navigate", True, False, 30),
            ("browser_inspect_v1", inspect, "browser.inspect", "inspect", False, False, 10),
            ("browser_screenshot_v1", screenshot, "browser.screenshot", "screenshot", True, True, 30),
            ("browser_download_v1", download, "browser.download", "download", True, True, 30),
            ("browser_click_v1", click, "browser.click", "click", True, False, 20),
            ("browser_fill_v1", fill, "browser.fill", "fill", True, False, 20),
            ("browser_submit_v1", submit, "browser.submit", "submit", True, True, 30),
        ):
            registry.register_tool(ToolRegistration(
                definition=ToolDefinition.from_schema(name, schema),
                version="1.0.0",
                provider_ref=self.provider_ref,
                provider_version=self.provider_version,
                provider_config_digest=self.provider_config_digest,
                capability=capability,
                action=action,
                resource_kind=ResourceKind.BROWSER_TAB,
                requires_approval=requires_approval,
                result_retention_class="standard",
                side_effect=side_effect,
                resource_scope_required=True,
                idempotency_required=side_effect,
                max_argument_bytes=16_384,
                max_result_bytes=5_242_880 if name == "browser_screenshot_v1" else 262_144,
                timeout_seconds=timeout,
            ))

    def _ensure_browser(self) -> None:
        if self._browser is not None:
            try:
                if self._browser.is_connected():
                    return
            except Exception:
                pass
            self._browser = None
            if self._playwright is not None:
                try:
                    self._playwright.stop()
                except Exception:
                    pass
                self._playwright = None
        try:
            from playwright.sync_api import sync_playwright
            self._playwright = sync_playwright().start()
            self._browser = self._playwright.chromium.launch(headless=self.headless)
            self._browser.on("disconnected", self._on_browser_disconnected)
        except Exception as error:
            if self._playwright is not None:
                try:
                    self._playwright.stop()
                except Exception:
                    pass
            self._playwright = self._browser = None
            raise PlaywrightUnavailable("Playwright Chromium could not be started") from error

    def _mark_session_unavailable(self, session: _BrowserSession, reason: str) -> None:
        with self._lock:
            if session.unavailable_reason is None:
                session.unavailable_reason = reason
                session.state.close()

    def _on_browser_disconnected(self) -> None:
        with self._lock:
            sessions = tuple(self._sessions.values())
        for session in sessions:
            self._mark_session_unavailable(session, "browser_disconnected")

    @staticmethod
    def _ensure_session_healthy(session: _BrowserSession) -> None:
        if session.unavailable_reason is not None:
            raise PlaywrightBrowserError(
                "browser session is unavailable after " + session.unavailable_reason
                + "; create a new isolated session instead of replaying the operation"
            )

    @staticmethod
    def _on_download(session: _BrowserSession, download) -> None:
        session.download_events += 1
        if not session.download_authorized or session.download_events > 1:
            try:
                download.cancel()
            except Exception:
                pass

    def _route_request(self, route, session: _BrowserSession) -> None:
        try:
            origin = BrowserOrigin.from_url(route.request.url).value
        except ValueError:
            route.abort()
            return
        if origin not in self.allowed_origins:
            route.abort()
            return
        try:
            is_main_navigation = route.request.is_navigation_request() and route.request.frame == session.page.main_frame
        except Exception:
            route.abort()
            return
        if is_main_navigation:
            current = session.state.current_observation
            expected_origin = current.origin.value if current is not None else session.navigation_origin
            if expected_origin is not None and origin != expected_origin:
                route.abort()
                return
        route.continue_()

    @staticmethod
    def _on_navigation(session: _BrowserSession, frame) -> None:
        if frame == session.page.main_frame:
            session.page_id = PageId.new()

    def _get_session(self, arguments) -> _BrowserSession:
        if not isinstance(arguments, dict) and not hasattr(arguments, "get"):
            raise TypeError("browser tool arguments must be an object")
        session_id = arguments.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id is required")
        with self._lock:
            session = self._sessions.get(session_id)
        if session is None:
            raise BrowserSessionNotFound("browser session is not registered in this provider")
        return session

    def _validate_current_binding(self, invocation, session: _BrowserSession, *, required: bool) -> None:
        current = session.state.current_observation
        if current is None:
            if required:
                raise BrowserObservationMismatch("browser session has no accepted observation")
            if any((
                invocation.tab_id is not None,
                invocation.origin is not None,
                invocation.observation_id is not None,
                invocation.observation_version is not None,
            )):
                raise BrowserObservationMismatch("initial navigation cannot claim an earlier observation")
            return
        expected_id = f"{session.session_id}:{current.sequence}"
        observed_at = invocation.observed_at
        if (
            session.page.url != session.observed_raw_url
            or self._safe_page_url(session.page.url) != current.page_url
        ):
            raise BrowserObservationMismatch("page URL changed after the accepted observation")
        if (
            invocation.tab_id != str(session.tab_id)
            or invocation.origin != current.origin.value
            or invocation.observation_id != expected_id
            or invocation.observation_version != current.revision
            or observed_at is None
            or observed_at.astimezone(timezone.utc) != current.observed_at
        ):
            raise BrowserObservationMismatch("trusted Task context is not bound to the current browser observation")

    def _observe(self, session: _BrowserSession) -> dict:
        raw_url = session.page.url
        origin = BrowserOrigin.from_url(raw_url)
        if origin.value not in self.allowed_origins:
            raise PermissionError("final page origin is not in the adapter allowlist")
        page_url = self._safe_page_url(raw_url)
        raw_slots = session.page.evaluate("""() => {
          const nodes = Array.from(document.querySelectorAll(
            'button,a[href],input:not([type=hidden]),textarea,select,[role=button]'
          ));
          const visible = nodes.filter((el) => {
            const r = el.getBoundingClientRect();
            const s = getComputedStyle(el);
            return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' &&
              s.display !== 'none' && el.getAttribute('aria-hidden') !== 'true';
          }).slice(0, 40);
          return visible.map((el) => {
            const tag = el.tagName.toLowerCase();
            const labels = el.labels ? Array.from(el.labels).map(x => x.innerText || '').join(' ') : '';
            const label = (el.getAttribute('aria-label') || labels ||
              el.getAttribute('placeholder') || el.innerText || el.getAttribute('title') || '').trim();
            const submit = Boolean(el.form) && ((tag === 'button' && el.type === 'submit') || (tag === 'input' && ['submit', 'image'].includes(el.type)));
            return {tag, type: el.type || '', submit, label: label.slice(0, 100), text: (el.innerText || '').trim().slice(0, 1000)};
          }).filter(x => x.label.length > 0);
        }""")
        slots = []
        for raw in raw_slots:
            tag = raw["tag"]
            label = raw["label"]
            sensitive = raw["type"] == "password" or bool(
                re.search(
                    r"(password|passcode|otp|one[- ]time|cvv|cvc|card|iban|secret|token|"
                    r"api.?key|ssn|social.?security|passport|national.?id|tax.?id|"
                    r"email|e-mail|phone|mobile|address|date.?of.?birth|"
                    r"şifre|sifre|parola|kart|doğrulama|tckn)",
                    label, re.IGNORECASE,
                )
                or re.search(
                    r"(?:bearer\\s+[A-Za-z0-9._~+/-]{16,}|sk-[A-Za-z0-9_-]{20,}|"
                    r"gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
                    r"(?:\\d[ -]?){13,19}|[A-Z]{2}\\d{2}[A-Z0-9]{11,30})",
                    raw["text"], re.IGNORECASE,
                )
            )
            kind = BrowserSlotKind.INPUT if tag in {"input", "textarea", "select"} else BrowserSlotKind.ACTION
            role = "input" if kind is BrowserSlotKind.INPUT else "submit" if raw["submit"] else "link" if tag == "a" else "button"
            slots.append(BrowserSlot(
                slot_ref=f"slot-{len(slots) + 1}",
                kind=kind,
                role=role,
                label=label,
                text="[REDACTED]" if sensitive else raw["text"],
                sensitive=sensitive,
            ))
        if not slots:
            slots.append(BrowserSlot(
                slot_ref="slot-1",
                kind=BrowserSlotKind.OUTPUT,
                role="output",
                label="page",
                text=session.page.title()[:1000],
            ))
        current = session.state.current_observation
        session.sequence += 1
        revision = (
            current.revision + 1
            if current is not None and current.page_id == session.page_id
            else 1
        )
        observation = BrowserObservation(
            browser_session_id=session.session_id,
            tab_id=session.tab_id,
            page_id=session.page_id,
            origin=origin,
            page_url=page_url,
            sequence=session.sequence,
            revision=revision,
            reason=BrowserObservationReason.MANUAL_REFRESH,
            observed_at=datetime.now(timezone.utc),
            slots=tuple(slots),
        )
        session.state.accept_observation(observation)
        session.observed_raw_url = raw_url
        return {
            "session_id": str(session.session_id),
            "tab_id": str(session.tab_id),
            "page_id": str(observation.page_id),
            "origin": observation.origin.value,
            "page_url": observation.page_url,
            "observation_id": f"{session.session_id}:{observation.sequence}",
            "sequence": observation.sequence,
            "revision": observation.revision,
            "snapshot_hash": observation.snapshot_hash,
            "observed_at": observation.observed_at.isoformat(),
            "slots": [
                {
                    "slot_ref": slot.slot_ref,
                    "kind": slot.kind.value,
                    "role": slot.role,
                    "label": slot.label,
                    "text": slot.text,
                    "sensitive": slot.sensitive,
                }
                for slot in observation.slots
            ],
        }

    def _execute_download(self, invocation, session: _BrowserSession, *, side_effect_guard) -> ToolResultWithArtifacts:
        self._validate_current_binding(invocation, session, required=True)
        current = session.state.current_observation
        if (
            invocation.arguments.get("expected_revision") != current.revision
            or invocation.arguments.get("expected_snapshot_hash") != current.snapshot_hash
        ):
            raise BrowserObservationMismatch("download request does not match the current page revision")
        target_ref = invocation.arguments.get("target_ref")
        slot = next((item for item in current.slots if item.slot_ref == target_ref), None)
        if slot is None or slot.kind is not BrowserSlotKind.ACTION or slot.role != "link":
            raise BrowserObservationMismatch("download requires an observed link target")
        if slot.sensitive:
            raise PermissionError("sensitive browser targets cannot initiate downloads")
        with side_effect_guard():
            self._check_live(invocation)
            locator = self._resolve_target(session.page, slot)
            session.download_authorized = True
            session.download_events = 0
            try:
                with session.page.expect_download(timeout=self._remaining_ms(invocation)) as pending:
                    locator.click(timeout=self._remaining_ms(invocation))
                download = pending.value
                self._check_live(invocation)
                if session.download_events != 1:
                    raise PlaywrightBrowserError("browser action triggered an unexpected number of downloads")
                try:
                    download_origin = BrowserOrigin.from_url(download.url).value
                except ValueError:
                    raise PermissionError("download URL is not a valid allowlisted HTTP(S) origin") from None
                if download_origin not in self.allowed_origins:
                    raise PermissionError("download origin is not in the adapter allowlist")
                if download.failure() is not None:
                    raise PlaywrightBrowserError("browser download failed")
                download_path = download.path()
                if download_path is None:
                    raise PlaywrightBrowserError("browser download has no completed temporary file")
                with Path(download_path).open("rb") as stream:
                    data = stream.read(5_242_881)
                if not data:
                    raise ValueError("empty browser downloads are not accepted")
                if len(data) > 5_242_880:
                    raise ValueError("browser download exceeds the 5 MiB artifact limit")
                self._check_live(invocation)
            finally:
                session.download_authorized = False
        suggested = Path(download.suggested_filename).name
        file_name = re.sub(r"[^A-Za-z0-9._-]+", "_", suggested).strip("._-")[:120]
        if not file_name:
            file_name = "browser-download.bin"
        return ToolResultWithArtifacts(
            result={
                "session_id": str(session.session_id),
                "tab_id": str(session.tab_id),
                "observation_id": f"{session.session_id}:{current.sequence}",
                "revision": current.revision,
                "snapshot_hash": current.snapshot_hash,
                "downloaded": True,
                "origin": download_origin,
            },
            artifacts=(ToolArtifactOutput(data, "application/octet-stream", file_name),),
        )

    def _execute_screenshot(self, invocation, session: _BrowserSession, *, side_effect_guard) -> ToolResultWithArtifacts:
        self._validate_current_binding(invocation, session, required=True)
        current = session.state.current_observation
        if (
            invocation.arguments.get("expected_revision") != current.revision
            or invocation.arguments.get("expected_snapshot_hash") != current.snapshot_hash
        ):
            raise BrowserObservationMismatch("screenshot request does not match the current page revision")
        with side_effect_guard():
            self._check_live(invocation)
            png = session.page.screenshot(
                type="png", full_page=False, animations="disabled",
                timeout=self._remaining_ms(invocation),
            )
            self._check_live(invocation)
        if not png.startswith(b"\x89PNG\r\n\x1a\n"):
            raise PlaywrightBrowserError("Chromium returned an invalid PNG screenshot")
        if len(png) > 5_242_880:
            raise ValueError("browser screenshot exceeds the 5 MiB artifact limit")
        return ToolResultWithArtifacts(
            result={
                "session_id": str(session.session_id),
                "tab_id": str(session.tab_id),
                "observation_id": f"{session.session_id}:{current.sequence}",
                "revision": current.revision,
                "snapshot_hash": current.snapshot_hash,
                "captured": True,
            },
            artifacts=(ToolArtifactOutput(png, "image/png", "browser-screenshot.png"),),
        )

    def _execute_action(self, invocation, session: _BrowserSession, *, side_effect_guard, action: str) -> dict:
        self._validate_current_binding(invocation, session, required=True)
        current = session.state.current_observation
        if invocation.arguments.get("expected_revision") != current.revision or invocation.arguments.get("expected_snapshot_hash") != current.snapshot_hash:
            raise BrowserObservationMismatch("action request does not match the current page revision")
        target_ref = invocation.arguments.get("target_ref")
        slot = next((item for item in current.slots if item.slot_ref == target_ref), None)
        if slot is None:
            raise BrowserObservationMismatch("action target is not present in the current observation")
        if slot.sensitive:
            raise PermissionError("sensitive browser targets cannot be changed through model-proposed actions")
        if action == "fill":
            if slot.kind is not BrowserSlotKind.INPUT:
                raise ValueError("fill requires an observed input target")
            value = invocation.arguments.get("value")
            if not isinstance(value, str) or len(value) > 8192:
                raise ValueError("fill value must be a string of at most 8192 characters")
        elif action == "click":
            if slot.kind is not BrowserSlotKind.ACTION or slot.role not in {"button", "link"}:
                raise ValueError("click requires an observed non-submit button or link")
        elif action == "submit":
            if slot.kind is not BrowserSlotKind.ACTION or slot.role != "submit":
                raise ValueError("submit requires an observed form submit control")
        else:
            raise ValueError("unsupported browser action")
        with side_effect_guard():
            self._check_live(invocation)
            locator = self._resolve_target(session.page, slot)
            if action == "fill":
                tag_type = locator.evaluate("(el) => ({tag: el.tagName.toLowerCase(), type: (el.type || '').toLowerCase()})")
                if tag_type["tag"] not in {"input", "textarea"} or tag_type["type"] in {
                    "password", "email", "tel", "hidden", "file", "checkbox", "radio", "submit",
                    "button", "image", "reset", "color", "range",
                }:
                    raise ValueError("fill target is not an allowed plain-text input")
                locator.fill(value, timeout=self._remaining_ms(invocation))
            else:
                locator.click(timeout=self._remaining_ms(invocation))
        with side_effect_guard():
            self._check_live(invocation)
            observation = self._observe(session)
        return {
            "action_id": str(BrowserActionId.new()), "action": action, "status": "succeeded",
            "expected_revision": current.revision, "resulting_sequence": observation["sequence"],
            "resulting_revision": observation["revision"], "resulting_snapshot_hash": observation["snapshot_hash"],
            "evidence_ref": "browser-observation:" + observation["observation_id"], "observation": observation,
        }

    @staticmethod
    def _resolve_target(page, slot: BrowserSlot):
        if slot.kind is BrowserSlotKind.INPUT:
            locator = page.get_by_label(slot.label, exact=True)
            count = locator.count()
            if count == 0:
                locator = page.get_by_placeholder(slot.label, exact=True)
                count = locator.count()
        else:
            role = "link" if slot.role == "link" else "button"
            locator = page.get_by_role(role, name=slot.label, exact=True)
            count = locator.count()
        if count != 1:
            raise BrowserObservationMismatch("accessible target must resolve to exactly one current element")
        if not locator.is_visible() or not locator.is_enabled():
            raise BrowserObservationMismatch("accessible target is not visible and enabled")
        return locator

    @staticmethod
    def _safe_page_url(value: str) -> str:
        """Keep useful path provenance while removing query, fragment and token-like segments."""
        parsed = urlsplit(value)
        safe_segments = []
        for segment in parsed.path.split("/"):
            if (
                len(segment) > 48
                or re.search(r"(token|secret|session|auth|key|code)", segment, re.IGNORECASE)
                or re.fullmatch(r"[A-Za-z0-9_-]{32,}", segment)
            ):
                safe_segments.append("[REDACTED]")
            else:
                safe_segments.append(segment[:128])
        path = "/".join(safe_segments)[:512] or "/"
        return f"{parsed.scheme}://{parsed.netloc}{path}"

    @staticmethod
    def _validate_url(value: object) -> str:
        if not isinstance(value, str) or not value or len(value) > 2048:
            raise ValueError("url must be a bounded non-empty string")
        try:
            parsed = urlsplit(value)
            port = parsed.port
            valid = (
                parsed.scheme in {"http", "https"}
                and bool(parsed.hostname)
                and parsed.username is None
                and parsed.password is None
                and (port is None or 1 <= port <= 65535)
                and not any(ord(char) < 32 for char in value)
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("browser navigation requires a valid HTTP(S) URL without credentials")
        return value

    def _remaining_ms(self, invocation) -> int:
        remaining = int((invocation.deadline_at - datetime.now(timezone.utc)).total_seconds() * 1000)
        if remaining <= 0:
            raise TimeoutError("browser tool deadline has expired")
        return max(1, min(self.action_timeout_ms, remaining))

    @staticmethod
    def _check_live(invocation) -> None:
        if invocation.is_cancelled():
            raise InterruptedError("browser tool was cancelled")
        if datetime.now(timezone.utc) >= invocation.deadline_at:
            raise TimeoutError("browser tool deadline has expired")
