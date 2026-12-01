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


if __name__ == "__main__":
    unittest.main()
