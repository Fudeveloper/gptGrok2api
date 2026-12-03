from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.st2at import ST2ATRuntime, create_router


class ST2ATIntegratedApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "st2at.db")
        self.runtime = ST2ATRuntime()
        self.runtime.ensure_initialized(db_path=self.db_path)

        app = FastAPI()
        app.include_router(create_router(self.runtime))
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    @patch("api.st2at.require_admin", return_value=None)
    def test_import_list_snapshot_and_backup_config(self, _mock_admin) -> None:
        imp = self.client.post(
            "/api/st2at/accounts/import",
            json={
                "text": "demo@example.com----Pass123!----JBSWY3DPEHPK3PXP\n",
                "auto_login": False,
            },
        )
        self.assertEqual(imp.status_code, 200)
        body = imp.json()
        self.assertEqual(body["created"], 1)

        lst = self.client.get("/api/st2at/accounts")
        self.assertEqual(lst.status_code, 200)
        self.assertEqual(lst.json()["total"], 1)

        snap = self.client.post("/api/st2at/backup/snapshots", json={"label": "test"})
        self.assertEqual(snap.status_code, 200)
        self.assertEqual(snap.json()["snapshot"]["total_accounts"], 1)
        self.assertEqual(snap.json()["snapshot"]["integrity"], "ok")

        cfg = self.client.put(
            "/api/st2at/backup/config",
            json={
                "url": "https://dav.example.com/dav",
                "username": "u",
                "password": "p",
                "encrypt_enabled": True,
                "encrypt_password": "secret",
                "retention_count": 15,
            },
        )
        self.assertEqual(cfg.status_code, 200)
        self.assertTrue(cfg.json()["password_configured"])
        self.assertTrue(cfg.json()["encrypt_password_configured"])
        self.assertEqual(cfg.json()["retention_count"], 15)


    @patch("api.st2at.require_admin", return_value=None)
    def test_list_accounts_sorted_by_created_at_desc_by_default(self, _mock_admin) -> None:
        store = self.runtime.store
        assert store is not None
        a1, _ = store.upsert_account(email="oldest@example.com")
        a2, _ = store.upsert_account(email="newest@example.com")
        a3, _ = store.upsert_account(email="middle@example.com")

        # Set explicit created_at values out-of-order relative to auto-increment id
        conn = store._connect()
        try:
            conn.execute("UPDATE accounts SET created_at = ? WHERE id = ?", ("2026-12-01T08:00:00+00:00", a1["id"]))
            conn.execute("UPDATE accounts SET created_at = ? WHERE id = ?", ("2026-12-03T10:00:00+00:00", a2["id"]))
            conn.execute("UPDATE accounts SET created_at = ? WHERE id = ?", ("2026-12-02T09:00:00+00:00", a3["id"]))
            conn.commit()
        finally:
            store._close(conn)

        resp_default = self.client.get("/api/st2at/accounts")
        self.assertEqual(resp_default.status_code, 200)
        emails_desc = [x["email"] for x in resp_default.json()["items"]]
        self.assertEqual(emails_desc, ["newest@example.com", "middle@example.com", "oldest@example.com"])
        self.assertTrue(all(x.get("created_at") for x in resp_default.json()["items"]))

        resp_asc = self.client.get("/api/st2at/accounts", params={"sort_by": "created_at", "sort_order": "asc"})
        self.assertEqual(resp_asc.status_code, 200)
        emails_asc = [x["email"] for x in resp_asc.json()["items"]]
        self.assertEqual(emails_asc, ["oldest@example.com", "middle@example.com", "newest@example.com"])

        # Filter by imported_from / imported_to (full ISO & date-only)
        resp_mid = self.client.get(
            "/api/st2at/accounts",
            params={"imported_from": "2026-12-02T00:00:00+00:00", "imported_to": "2026-12-02T23:59:59+00:00"},
        )
        self.assertEqual(resp_mid.status_code, 200)
        self.assertEqual([x["email"] for x in resp_mid.json()["items"]], ["middle@example.com"])

        resp_since = self.client.get("/api/st2at/accounts", params={"imported_from": "2026-12-02"})
        self.assertEqual(resp_since.status_code, 200)
        self.assertEqual([x["email"] for x in resp_since.json()["items"]], ["newest@example.com", "middle@example.com"])

if __name__ == "__main__":
    unittest.main()
