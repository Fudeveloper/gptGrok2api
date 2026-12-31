from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from services.protocol import conversation


class _FakeBackend:
    def __init__(self, access_token: str = "", proxy_profile=None) -> None:
        self.access_token = access_token
        self.proxy_profile = proxy_profile or SimpleNamespace(
            proxy_url="http://chatgpt-account-pool-mihomo:7903",
            proxy_source="default_group",
            egress_key="group:mihomo-pool:mihomo-03-us",
            egress_label="mihomo-pool/US-03",
            proxy_group_id="mihomo-pool",
            proxy_node_id="mihomo-03-us",
            proxy_node_name="US-03",
            image_concurrency_limit=4,
            egress_mode="direct",
        )
        self.account_email = "test@example.com"
        self.closed = False

    def close(self) -> None:
        self.closed = True


class StreamTextDeltasFallbackTest(unittest.TestCase):
    def test_retries_with_fallback_proxy_on_curl_35_before_emit(self) -> None:
        primary_profile = SimpleNamespace(
            proxy_url="http://chatgpt-account-pool-mihomo:7903",
            proxy_source="default_group",
            egress_key="group:mihomo-pool:mihomo-03-us",
            egress_label="mihomo-pool/US-03",
            proxy_group_id="mihomo-pool",
            proxy_node_id="mihomo-03-us",
            proxy_node_name="US-03",
            image_concurrency_limit=4,
            egress_mode="direct",
        )
        fallback_profile = SimpleNamespace(
            proxy_url="",
            proxy_source="fallback_direct",
            egress_key="direct",
            egress_label="direct",
            proxy_group_id="",
            proxy_node_id="",
            proxy_node_name="",
            image_concurrency_limit=0,
            egress_mode="direct",
        )
        created: list[_FakeBackend] = []

        def fake_backend_factory(access_token="", proxy_profile=None):
            b = _FakeBackend(access_token=access_token, proxy_profile=proxy_profile or primary_profile)
            created.append(b)
            return b

        attempt = {"n": 0}

        def fake_events(active_backend, **_kwargs):
            attempt["n"] += 1
            if attempt["n"] == 1:
                raise RuntimeError("Failed to perform, curl: (35) BoringSSL SSL_connect: Connection closed abruptly")
            yield {"type": "conversation.delta", "delta": "{\"ok\":true}"}

        seed_backend = _FakeBackend(access_token="tok-1", proxy_profile=primary_profile)
        req = conversation.ConversationRequest(model="gpt-5-mini", messages=[{"role": "user", "content": "hi"}])
        with (
            patch.object(conversation, "OpenAIBackendAPI", side_effect=fake_backend_factory),
            patch.object(conversation, "conversation_events", side_effect=fake_events),
            patch.object(conversation.proxy_settings, "get_fallback_proxy_reference", return_value="direct"),
            patch.object(conversation.proxy_settings, "get_fallback_profile", return_value=fallback_profile),
            patch.object(conversation.account_service, "mark_text_used"),
            patch.object(conversation, "_remember_text_account", return_value="test@example.com"),
            patch.object(conversation, "_text_account_email", return_value="test@example.com"),
        ):
            chunks = list(conversation.stream_text_deltas(seed_backend, req))

        self.assertEqual("".join(chunks), "{\"ok\":true}")
        self.assertEqual(len(created), 2)
        self.assertIs(created[1].proxy_profile, fallback_profile)
        self.assertTrue(all(b.closed for b in created))

    def test_does_not_retry_fallback_after_emitting_delta(self) -> None:
        primary_profile = _FakeBackend(access_token="tok-1").proxy_profile
        fallback_profile = SimpleNamespace(proxy_url="", egress_key="direct", egress_label="direct")
        calls = {"n": 0}

        def fake_events(active_backend, **_kwargs):
            calls["n"] += 1
            yield {"type": "conversation.delta", "delta": "partial"}
            raise RuntimeError("curl: (35) SSL_connect failed")

        seed_backend = _FakeBackend(access_token="tok-1", proxy_profile=primary_profile)
        req = conversation.ConversationRequest(model="gpt-5-mini", messages=[{"role": "user", "content": "hi"}])
        with (
            patch.object(conversation, "OpenAIBackendAPI", side_effect=lambda access_token="", proxy_profile=None: _FakeBackend(access_token, proxy_profile or primary_profile)),
            patch.object(conversation, "conversation_events", side_effect=fake_events),
            patch.object(conversation.proxy_settings, "get_fallback_proxy_reference", return_value="direct"),
            patch.object(conversation.proxy_settings, "get_fallback_profile", return_value=fallback_profile),
            patch.object(conversation, "_remember_text_account", return_value="test@example.com"),
            patch.object(conversation, "_text_account_email", return_value="test@example.com"),
        ):
            gen = conversation.stream_text_deltas(seed_backend, req)
            self.assertEqual(next(gen), "partial")
            with self.assertRaises(RuntimeError):
                list(gen)

        self.assertEqual(calls["n"], 1)

    def test_does_not_retry_when_fallback_matches_current_egress(self) -> None:
        direct_profile = SimpleNamespace(
            proxy_url="",
            proxy_source="direct",
            egress_key="direct",
            egress_label="direct",
            proxy_group_id="",
            proxy_node_id="",
            proxy_node_name="",
            image_concurrency_limit=0,
            egress_mode="direct",
        )
        calls = {"n": 0}

        def fake_events(active_backend, **_kwargs):
            calls["n"] += 1
            raise RuntimeError("curl: (35) SSL_connect failed")

        seed_backend = _FakeBackend(access_token="tok-1", proxy_profile=direct_profile)
        req = conversation.ConversationRequest(model="gpt-5-mini", messages=[{"role": "user", "content": "hi"}])
        with (
            patch.object(conversation, "OpenAIBackendAPI", side_effect=lambda access_token="", proxy_profile=None: _FakeBackend(access_token, proxy_profile or direct_profile)),
            patch.object(conversation, "conversation_events", side_effect=fake_events),
            patch.object(conversation.proxy_settings, "get_fallback_proxy_reference", return_value="direct"),
            patch.object(conversation.proxy_settings, "get_fallback_profile", return_value=direct_profile),
            patch.object(conversation, "_remember_text_account", return_value="test@example.com"),
            patch.object(conversation, "_text_account_email", return_value="test@example.com"),
        ):
            with self.assertRaises(RuntimeError):
                list(conversation.stream_text_deltas(seed_backend, req))

        self.assertEqual(calls["n"], 1)

    def test_invalid_token_still_switches_account(self) -> None:
        calls: list[str] = []

        def fake_events(active_backend, **_kwargs):
            calls.append(active_backend.access_token)
            if active_backend.access_token == "tok-bad":
                raise RuntimeError("token_invalidated: authentication token has been invalidated")
            yield {"type": "conversation.delta", "delta": "ok"}

        seed_backend = _FakeBackend(access_token="tok-bad")
        req = conversation.ConversationRequest(model="gpt-5-mini", messages=[{"role": "user", "content": "hi"}])
        with (
            patch.object(conversation, "OpenAIBackendAPI", side_effect=lambda access_token="", proxy_profile=None: _FakeBackend(access_token, proxy_profile)),
            patch.object(conversation, "conversation_events", side_effect=fake_events),
            patch.object(conversation.account_service, "refresh_access_token", return_value="tok-bad"),
            patch.object(conversation.account_service, "handle_invalid_token"),
            patch.object(conversation.account_service, "get_text_access_token", return_value="tok-good"),
            patch.object(conversation.account_service, "mark_text_used"),
            patch.object(conversation, "_remember_text_account", return_value="test@example.com"),
            patch.object(conversation, "_text_account_email", return_value="test@example.com"),
        ):
            chunks = list(conversation.stream_text_deltas(seed_backend, req))

        self.assertEqual(calls, ["tok-bad", "tok-good"])
        self.assertEqual("".join(chunks), "ok")


if __name__ == "__main__":
    unittest.main()
