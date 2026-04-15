from __future__ import annotations

import os
import unittest

from robot_crawler.database.auth_utils import (
    issue_access_refresh,
    jwt_decode,
    jwt_encode,
    make_csrf_token,
    password_strong_enough,
    pbkdf2_hash,
    pbkdf2_verify,
    verify_csrf_token,
)


class TestAuthUtils(unittest.TestCase):
    def test_hash_and_verify(self):
        h = pbkdf2_hash("Aa1!abcd")
        self.assertTrue(pbkdf2_verify("Aa1!abcd", h))
        self.assertFalse(pbkdf2_verify("wrong", h))

    def test_password_strength(self):
        self.assertTrue(password_strong_enough("Aa1!abcd"))
        self.assertFalse(password_strong_enough("weak"))

    def test_jwt(self):
        secret = "s"
        tok = jwt_encode({"sub": "1", "exp": 9999999999}, secret=secret)
        self.assertIsNotNone(jwt_decode(tok, secret=secret))
        self.assertIsNone(jwt_decode(tok, secret="x"))

    def test_csrf(self):
        t = make_csrf_token("s")
        self.assertTrue(verify_csrf_token(t, "s"))
        self.assertFalse(verify_csrf_token(t, "x"))

    def test_issue_tokens(self):
        a, r, ea, er, jti = issue_access_refresh(1, secret="s", remember=False)
        self.assertTrue(a and r and jti)


if __name__ == "__main__":
    unittest.main()

