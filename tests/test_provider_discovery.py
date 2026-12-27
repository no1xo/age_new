import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from age_new.model_registry import ModelCapability, ModelModality, ModelRegistry
from age_new.openai_compatible_provider import (
    OpenAICompatibleAPI,
    OpenAICompatibleEndpointProfile,
    OpenAICompatibleProvider,
    ProviderHTTPError,
    ProviderProtocolError,
)
from age_new.openai_sdk_provider import OpenAISDKProvider
from age_new.provider_discovery import (
    ProviderDiscoveryProtocolError,
    ProviderModelInventory,
    parse_provider_model_inventory,
)


def _capabilities():
    return {
        "schema_version": 1,
        "capabilities": ["text_generation", "tool_calling", "vision"],
        "input_modalities": ["text", "image"],
        "output_modalities": ["text"],
        "context_window_tokens": 8192,
        "max_output_tokens": 1024,
        "tokenizer_id": "fixture-tokenizer",
    }


class _InventoryServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.paths.append(self.path)
        self.server.auth_headers.append(self.headers.get("Authorization"))
        if self.server.redirect_to is not None and self.path == "/v1/models":
            self.send_response(302)
            self.send_header("Location", self.server.redirect_to)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path != "/v1/models":
            self.server.redirect_followed += 1
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(self.server.status_code)
        self.send_header("Content-Type", self.server.content_type)
        self.send_header("Content-Length", str(len(self.server.response_body)))
        self.send_header("x-request-id", "inventory-request-123")
        self.end_headers()
        self.wfile.write(self.server.response_body)

    def do_POST(self):
        self.send_response(405)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format, *args):
        return


class ProviderDiscoveryParserTests(unittest.TestCase):
    def test_standard_models_inventory_does_not_guess_capabilities(self):
        payload = json.dumps({
            "object": "list",
            "data": [
                {"id": "gpt-4o", "object": "model", "created": 1700000000, "owned_by": "provider"},
                {"id": "local-model", "owned_by": "local"},
            ],
        }).encode()
        inventory = parse_provider_model_inventory(
            payload, provider_ref="provider-a", max_models=10, max_payload_bytes=4096,
        )
        self.assertIsInstance(inventory, ProviderModelInventory)
        self.assertEqual(inventory.provider_ref, "provider-a")
        self.assertEqual([item.model_id for item in inventory.models], ["gpt-4o", "local-model"])
        self.assertIsNone(inventory.models[0].capability_declaration)
        self.assertEqual(inventory.models[0].capability_status, "unknown")

    def test_explicit_age_new_capability_extension_is_parsed_as_untrusted_metadata(self):
        payload = json.dumps({
            "data": [{
                "id": "local-vision-model",
                "age_new_capabilities": _capabilities(),
            }],
        }).encode()
        inventory = parse_provider_model_inventory(
            payload, provider_ref="provider-a", max_models=10, max_payload_bytes=4096,
        )
        entry = inventory.models[0]
        self.assertEqual(entry.capability_status, "provider_declared_untrusted")
        self.assertEqual(
            entry.capability_declaration.capabilities,
            (ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING, ModelCapability.VISION),
        )
        self.assertIn(ModelModality.IMAGE, entry.capability_declaration.input_modalities)
        self.assertEqual(entry.capability_declaration.context_window_tokens, 8192)

    def test_malformed_capability_extension_fails_closed(self):
        extension = _capabilities()
        extension["capabilities"] = ["text_generation", "not-a-capability"]
        payload = json.dumps({"data": [{"id": "model", "age_new_capabilities": extension}]}).encode()
        with self.assertRaises(ProviderDiscoveryProtocolError):
            parse_provider_model_inventory(payload, provider_ref="provider-a", max_models=10, max_payload_bytes=4096)

    def test_duplicate_model_ids_and_model_count_overflow_are_rejected(self):
        duplicate = json.dumps({"data": [{"id": "same"}, {"id": "same"}]}).encode()
        with self.assertRaises(ProviderDiscoveryProtocolError):
            parse_provider_model_inventory(duplicate, provider_ref="provider-a", max_models=10, max_payload_bytes=4096)
        overflow = json.dumps({"data": [{"id": "one"}, {"id": "two"}]}).encode()
        with self.assertRaises(ProviderDiscoveryProtocolError):
            parse_provider_model_inventory(overflow, provider_ref="provider-a", max_models=1, max_payload_bytes=4096)

    def test_parser_enforces_explicit_payload_byte_limit(self):
        payload = json.dumps({"data": [{"id": "model"}]}).encode()
        with self.assertRaises(ProviderDiscoveryProtocolError):
            parse_provider_model_inventory(
                payload, provider_ref="provider-a", max_models=10,
                max_payload_bytes=4,
            )

    def test_invalid_json_and_unsupported_schema_version_are_rejected(self):
        with self.assertRaises(ProviderDiscoveryProtocolError):
            parse_provider_model_inventory(b"{", provider_ref="provider-a", max_models=10, max_payload_bytes=4096)
        extension = _capabilities()
        extension["schema_version"] = True
        payload = json.dumps({"data": [{"id": "model", "age_new_capabilities": extension}]}).encode()
        with self.assertRaises(ProviderDiscoveryProtocolError):
            parse_provider_model_inventory(payload, provider_ref="provider-a", max_models=10, max_payload_bytes=4096)


class ProviderDiscoveryHTTPTests(unittest.TestCase):
    def setUp(self):
        self.server = _InventoryServer(("127.0.0.1", 0), _Handler)
        self.server.response_body = json.dumps({
            "object": "list",
            "data": [{"id": "fixture-model", "owned_by": "fixture"}],
        }).encode()
        self.server.content_type = "application/json"
        self.server.status_code = 200
        self.server.redirect_to = None
        self.server.redirect_followed = 0
        self.server.paths = []
        self.server.auth_headers = []
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}/v1"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def _profile(self, **options):
        return OpenAICompatibleEndpointProfile.from_base_url(
            self.base_url, OpenAICompatibleAPI.CHAT_COMPLETIONS, **options,
        )

    def test_provider_uses_bounded_read_only_models_get_and_does_not_register(self):
        provider = OpenAICompatibleProvider(
            "provider-a", self._profile(api_key="test-secret"),
        )
        inventory = provider.discover_models(max_models=4)
        self.assertEqual(inventory.provider_ref, "provider-a")
        self.assertEqual(inventory.models[0].model_id, "fixture-model")
        self.assertEqual(inventory.provider_request_ref, "inventory-request-123")
        self.assertEqual(self.server.paths, ["/v1/models"])
        self.assertEqual(self.server.auth_headers, ["Bearer test-secret"])
        registry = ModelRegistry()
        self.assertEqual(registry.list(), ())

    def test_responses_profile_derives_the_same_models_inventory_path(self):
        profile = OpenAICompatibleEndpointProfile.from_base_url(
            self.base_url, OpenAICompatibleAPI.RESPONSES,
        )
        self.assertEqual(profile.models_url, self.base_url + "/models")

    def test_invalid_model_count_is_rejected_before_network_call(self):
        provider = OpenAICompatibleProvider("provider-a", self._profile())
        with self.assertRaises(ValueError):
            provider.discover_models(max_models=0)
        self.assertEqual(self.server.paths, [])

    def test_official_sdk_provider_uses_same_non_invasive_discovery_contract(self):
        provider = OpenAISDKProvider(
            "provider-sdk", self._profile(), client=object(),
        )
        inventory = provider.discover_models(max_models=4)
        self.assertEqual(inventory.provider_ref, "provider-sdk")
        self.assertEqual(self.server.paths, ["/v1/models"])

    def test_auth_failure_is_typed_and_does_not_leak_credentials(self):
        self.server.status_code = 401
        provider = OpenAICompatibleProvider(
            "provider-a", self._profile(api_key="discovery-secret"),
        )
        with self.assertRaises(ProviderHTTPError) as raised:
            provider.discover_models(max_models=4)
        self.assertEqual(raised.exception.status_code, 401)
        self.assertNotIn("discovery-secret", str(raised.exception))

    def test_redirects_are_not_followed(self):
        self.server.redirect_to = "http://127.0.0.1/redirect-target"
        provider = OpenAICompatibleProvider("provider-a", self._profile())
        with self.assertRaises(ProviderHTTPError) as raised:
            provider.discover_models(max_models=4)
        self.assertEqual(raised.exception.status_code, 302)
        self.assertEqual(self.server.redirect_followed, 0)

    def test_content_type_and_response_size_are_bounded(self):
        self.server.content_type = "text/html"
        provider = OpenAICompatibleProvider("provider-a", self._profile())
        with self.assertRaises(ProviderProtocolError):
            provider.discover_models(max_models=4)
        self.server.content_type = "application/json"
        provider = OpenAICompatibleProvider(
            "provider-a", self._profile(max_response_bytes=32),
        )
        with self.assertRaises(ProviderProtocolError):
            provider.discover_models(max_models=4)


if __name__ == "__main__":
    unittest.main()
