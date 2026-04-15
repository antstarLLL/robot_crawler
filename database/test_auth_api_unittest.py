from __future__ import annotations

import os
import sys
import unittest
import uuid

from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG_DIR = _HERE.parent
_WS_ROOT = _PKG_DIR.parent
if str(_WS_ROOT) not in sys.path:
    sys.path.insert(0, str(_WS_ROOT))


class TestAuthApi(unittest.TestCase):
    def test_register_login_flow(self):
        from fastapi.testclient import TestClient
        from robot_crawler.database.auth_server import app

        os.environ["DEBUG_AUTH"] = "1"
        client = TestClient(app)

        r = client.get("/auth/csrf")
        csrf = r.json()["csrf_token"]
        uname = "user_" + uuid.uuid4().hex[:8]
        r = client.post(
            "/auth/register",
            json={
                "username": uname,
                "password": "Aa1!abcd",
                "confirm_password": "Aa1!abcd",
            },
        )
        self.assertEqual(r.status_code, 200)

        # login
        r = client.post("/auth/login", json={"login": uname, "password": "Aa1!abcd", "remember_me": True, "csrf_token": csrf})
        self.assertEqual(r.status_code, 200)
        self.assertIn("access_token", r.cookies)
        self.assertIn("refresh_token", r.cookies)

        # me
        r = client.get("/auth/me")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["username"], uname)

        # logout
        r = client.post("/auth/logout")
        self.assertEqual(r.status_code, 200)


if __name__ == "__main__":
    unittest.main()
