import unittest
from datetime import datetime, timedelta, timezone
from threading import Lock
from unittest.mock import patch

from services.account_service import AccountService


class AccountServiceSessionImportTests(unittest.TestCase):
    def test_prepare_account_payload_keeps_camel_case_session_tokens(self) -> None:
        payload = AccountService._prepare_account_payload(
            {
                "type": "codex",
                "accessToken": "access-token",
                "refreshToken": "refresh-token",
                "idToken": "id-token",
                "sessionToken": "session-token",
                "expiresAt": "2026-07-12T00:00:00Z",
            }
        )

        self.assertEqual(
            payload,
            {
                "access_token": "access-token",
                "refresh_token": "refresh-token",
                "id_token": "id-token",
                "session_token": "session-token",
                "expired": "2026-07-12T00:00:00Z",
                "export_type": "codex",
                "source_type": "codex",
            },
        )

    def test_prepare_account_payload_prefers_existing_snake_case_tokens(self) -> None:
        payload = AccountService._prepare_account_payload(
            {
                "access_token": "access-token",
                "refresh_token": "stored-refresh-token",
                "refreshToken": "browser-refresh-token",
            }
        )

        self.assertEqual(payload["refresh_token"], "stored-refresh-token")
        self.assertNotIn("refreshToken", payload)

    def test_chatgpt_web_session_is_not_scheduled_for_platform_oauth_refresh(self) -> None:
        service = object.__new__(AccountService)
        due_at = service._refresh_token_keepalive_due_at(
            {"source_type": "chatgpt_web", "refresh_token": "browser-session-refresh"},
            datetime.now(timezone.utc),
        )

        self.assertIsNone(due_at)

    def test_ready_pix_checkout_rejects_later_failure_state(self) -> None:
        final_url = "https://payments.stripe.com/qr/instructions/pix-ready"
        service = object.__new__(AccountService)
        service._lock = Lock()
        service._token_aliases = {}
        service._image_inflight = {}
        service._accounts = {
            "live-token": {
                "access_token": "live-token",
                "checkout_link_status": "ready",
                "checkout_final_url": final_url,
                "checkout_attempt_count": 3,
                "checkout_last_error": None,
                "checkout_billing_address": {
                    "country": "BR",
                    "postal_code": "01310100",
                },
            }
        }

        with patch.object(service, "_save_accounts"):
            updated = service.update_account(
                "live-token",
                {
                    "checkout_link_status": "pending",
                    "checkout_attempt_count": 4,
                    "checkout_last_error": "approve blocked",
                    "checkout_last_error_at": "2026-07-14T15:00:00+00:00",
                    "checkout_billing_address": None,
                },
                quiet=True,
            )

        self.assertIsNotNone(updated)
        self.assertEqual(updated["checkout_link_status"], "ready")
        self.assertEqual(updated["checkout_final_url"], final_url)
        self.assertEqual(updated["checkout_attempt_count"], 3)
        self.assertIsNone(updated["checkout_last_error"])
        self.assertEqual(
            updated["checkout_billing_address"],
            {"country": "BR", "postal_code": "01310100"},
        )

    def test_ready_pix_checkout_accepts_a_complete_new_success(self) -> None:
        old_url = "https://payments.stripe.com/qr/instructions/pix-old"
        new_url = "https://payments.stripe.com/qr/instructions/pix-new"
        service = object.__new__(AccountService)
        service._lock = Lock()
        service._token_aliases = {}
        service._image_inflight = {}
        service._accounts = {
            "live-token": {
                "access_token": "live-token",
                "checkout_link_status": "ready",
                "checkout_final_url": old_url,
            }
        }

        with patch.object(service, "_save_accounts"):
            updated = service.update_account(
                "live-token",
                {
                    "checkout_link_status": "ready",
                    "checkout_final_url": new_url,
                    "checkout_last_error": None,
                },
                quiet=True,
            )

        self.assertIsNotNone(updated)
        self.assertEqual(updated["checkout_final_url"], new_url)

    def test_ready_upi_checkout_rejects_later_failure_state(self) -> None:
        final_url = "https://payments.stripe.com/upi/instructions/upi-ready?client_secret=secret"
        service = object.__new__(AccountService)
        service._lock = Lock()
        service._token_aliases = {}
        service._image_inflight = {}
        service._accounts = {
            "live-token": {
                "access_token": "live-token",
                "checkout_link_status": "ready",
                "checkout_final_url": final_url,
                "checkout_attempt_count": 5,
                "checkout_billing_address": {"country": "IN", "postal_code": "700016"},
            }
        }

        with patch.object(service, "_save_accounts"):
            updated = service.update_account(
                "live-token",
                {
                    "checkout_link_status": "failed",
                    "checkout_attempt_count": 6,
                    "checkout_last_error": "approve blocked",
                    "checkout_billing_address": None,
                },
                quiet=True,
            )

        self.assertIsNotNone(updated)
        self.assertEqual(updated["checkout_link_status"], "ready")
        self.assertEqual(updated["checkout_final_url"], final_url)
        self.assertEqual(updated["checkout_attempt_count"], 5)
        self.assertEqual(
            updated["checkout_billing_address"],
            {"country": "IN", "postal_code": "700016"},
        )


class AccountRemoteCheckTTLTest(unittest.TestCase):
    def _make_service(self, account: dict) -> AccountService:
        from threading import Condition

        svc = object.__new__(AccountService)
        svc._lock = Lock()
        svc._image_slot_condition = Condition(svc._lock)
        svc._index = 0
        svc._token_aliases = {}
        svc._image_inflight = {}
        svc._remote_check_monotonic = {}
        svc._accounts = {account["access_token"]: dict(account)}
        return svc

    def test_fresh_account_skips_fetch_remote_info(self) -> None:
        import time

        acc = {
            "access_token": "tok-fresh",
            "status": "正常",
            "type": "free",
            "quota": 5,
            "image_quota_unknown": False,
        }
        svc = self._make_service(acc)
        svc._remote_check_monotonic["tok-fresh"] = time.monotonic()

        from services.account_service import config as acc_config
        with (
            patch.object(type(acc_config), "account_remote_check_ttl_secs", new=property(lambda _self: 90.0)),
            patch.object(type(acc_config), "image_account_concurrency", new=property(lambda _self: 3)),
            patch.object(svc, "fetch_remote_info") as mock_fetch,
        ):
            token = svc.get_available_access_token()

        self.assertEqual(token, "tok-fresh")
        mock_fetch.assert_not_called()

    def test_low_quota_unknown_or_expired_calls_fetch_remote_info(self) -> None:
        import time

        cases = [
            ("quota_one", {"access_token": "tok-1", "status": "正常", "type": "free", "quota": 1, "image_quota_unknown": False}, 0.0),
            ("unknown_quota", {"access_token": "tok-2", "status": "正常", "type": "free", "quota": 5, "image_quota_unknown": True}, 0.0),
            ("expired_ttl", {"access_token": "tok-3", "status": "正常", "type": "free", "quota": 5, "image_quota_unknown": False}, 120.0),
        ]
        for label, acc, age_secs in cases:
            with self.subTest(label=label):
                svc = self._make_service(acc)
                svc._remote_check_monotonic[acc["access_token"]] = time.monotonic() - age_secs
                from services.account_service import config as acc_config
                with (
                    patch.object(type(acc_config), "account_remote_check_ttl_secs", new=property(lambda _self: 90.0)),
                    patch.object(type(acc_config), "image_account_concurrency", new=property(lambda _self: 3)),
                    patch.object(svc, "fetch_remote_info", return_value=acc) as mock_fetch,
                ):
                    token = svc.get_available_access_token()
                self.assertEqual(token, acc["access_token"])
                mock_fetch.assert_called_once_with(acc["access_token"], "get_available_access_token")

    def test_persisted_last_remote_checked_at_hit_formats(self) -> None:
        now = datetime.now(timezone.utc)
        fresh = now - timedelta(seconds=30)
        cases = [
            ("z_suffix", fresh.strftime("%Y-%m-%dT%H:%M:%SZ")),
            ("utc_offset", fresh.isoformat()),
            ("non_utc_offset", fresh.astimezone(timezone(timedelta(hours=8))).isoformat()),
            ("naive_iso", fresh.replace(tzinfo=None).isoformat()),
        ]
        from services.account_service import config as acc_config

        for label, timestamp in cases:
            with self.subTest(label=label):
                acc = {
                    "access_token": f"tok-{label}",
                    "status": "正常",
                    "type": "free",
                    "quota": 5,
                    "image_quota_unknown": False,
                    "last_remote_check_result": "ok",
                    "last_remote_checked_at": timestamp,
                }
                svc = self._make_service(acc)
                with (
                    patch.object(type(acc_config), "account_remote_check_ttl_secs", new=property(lambda _self: 90.0)),
                    patch.object(type(acc_config), "image_account_concurrency", new=property(lambda _self: 3)),
                    patch.object(svc, "fetch_remote_info") as mock_fetch,
                ):
                    self.assertTrue(svc._is_remote_check_fresh(acc["access_token"], acc))
                    token = svc.get_available_access_token()
                self.assertEqual(token, acc["access_token"])
                mock_fetch.assert_not_called()

    def test_persisted_last_remote_checked_at_miss_and_invalid_fallbacks(self) -> None:
        now = datetime.now(timezone.utc)
        expired = now - timedelta(seconds=120)
        fresh = now - timedelta(seconds=30)
        future = now + timedelta(seconds=30)
        cases = [
            ("expired_z", "ok", expired.strftime("%Y-%m-%dT%H:%M:%SZ")),
            ("expired_utc_offset", "ok", expired.isoformat()),
            ("expired_naive_iso", "ok", expired.replace(tzinfo=None).isoformat()),
            ("future_timestamp", "ok", future.isoformat()),
            ("invalid_string", "ok", "not-a-datetime"),
            ("empty_string", "ok", ""),
            ("none_value", "ok", None),
            ("non_ok_result", "error", fresh.isoformat()),
        ]
        from services.account_service import config as acc_config

        for label, check_result, timestamp in cases:
            with self.subTest(label=label):
                acc = {
                    "access_token": f"tok-{label}",
                    "status": "正常",
                    "type": "free",
                    "quota": 5,
                    "image_quota_unknown": False,
                    "last_remote_check_result": check_result,
                    "last_remote_checked_at": timestamp,
                }
                svc = self._make_service(acc)
                with (
                    patch.object(type(acc_config), "account_remote_check_ttl_secs", new=property(lambda _self: 90.0)),
                    patch.object(type(acc_config), "image_account_concurrency", new=property(lambda _self: 3)),
                    patch.object(svc, "fetch_remote_info", return_value=acc) as mock_fetch,
                ):
                    self.assertFalse(svc._is_remote_check_fresh(acc["access_token"], acc))
                    token = svc.get_available_access_token()
                self.assertEqual(token, acc["access_token"])
                mock_fetch.assert_called_once_with(acc["access_token"], "get_available_access_token")


if __name__ == "__main__":
    unittest.main()
