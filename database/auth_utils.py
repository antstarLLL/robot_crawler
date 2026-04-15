import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple


def now_ts() -> int:
    return int(time.time())


def pbkdf2_hash(password: str, *, salt: Optional[bytes] = None, rounds: int = 200_000) -> str:
    s = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), s, rounds, dklen=32)
    return "pbkdf2$sha256$%d$%s$%s" % (rounds, base64.urlsafe_b64encode(s).decode().rstrip("="), base64.urlsafe_b64encode(dk).decode().rstrip("="))


def pbkdf2_verify(password: str, stored: str) -> bool:
    try:
        scheme, algo, rounds_s, salt_b64, dk_b64 = stored.split("$", 4)
        if scheme != "pbkdf2" or algo != "sha256":
            return False
        rounds = int(rounds_s)
        salt = base64.urlsafe_b64decode(salt_b64 + "===")
        expect = base64.urlsafe_b64decode(dk_b64 + "===")
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, rounds, dklen=len(expect))
        return hmac.compare_digest(dk, expect)
    except Exception:
        return False


def password_strong_enough(pw: str) -> bool:
    # 用户要求取消过多限制，简单如 123456 也能通过。
    # 这里仅做最基本的长度检查（例如至少 1 位），确保不为空即可。
    return len(pw or "") >= 1


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def b64url_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "===")


def jwt_encode(payload: Dict[str, Any], *, secret: str, alg: str = "HS256") -> str:
    header = {"alg": alg, "typ": "JWT"}
    h = b64url(json.dumps(header, separators=(",", ":"), ensure_ascii=False).encode())
    p = b64url(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode())
    signing = f"{h}.{p}".encode()
    sig = hmac.new(secret.encode(), signing, hashlib.sha256).digest()
    return f"{h}.{p}.{b64url(sig)}"


def jwt_decode(token: str, *, secret: str) -> Optional[Dict[str, Any]]:
    try:
        h, p, s = token.split(".")
        signing = f"{h}.{p}".encode()
        sig = b64url_decode(s)
        if not hmac.compare_digest(hmac.new(secret.encode(), signing, hashlib.sha256).digest(), sig):
            return None
        payload = json.loads(b64url_decode(p).decode())
        if "exp" in payload and int(payload["exp"]) < now_ts():
            return None
        return payload
    except Exception:
        return None


def new_token_id() -> str:
    return secrets.token_urlsafe(24)


def issue_access_refresh(user_id: int, *, secret: str, remember: bool = False) -> Tuple[str, str, int, int, str]:
    now = now_ts()
    access_ttl = 900
    refresh_ttl = 60 * 60 * 24 * (30 if remember else 7)
    jti = new_token_id()
    access = jwt_encode({"sub": str(user_id), "iat": now, "exp": now + access_ttl, "jti": new_token_id()}, secret=secret)
    refresh = jwt_encode({"sub": str(user_id), "iat": now, "exp": now + refresh_ttl, "jti": jti, "typ": "refresh"}, secret=secret)
    return access, refresh, now + access_ttl, now + refresh_ttl, jti


def make_csrf_token(secret: str) -> str:
    val = new_token_id()
    mac = hmac.new(secret.encode(), val.encode(), hashlib.sha256).digest()
    return f"{val}.{b64url(mac)}"


def verify_csrf_token(token: str, secret: str) -> bool:
    try:
        val, mac_b64 = token.split(".", 1)
        mac = b64url_decode(mac_b64)
        expect = hmac.new(secret.encode(), val.encode(), hashlib.sha256).digest()
        return hmac.compare_digest(mac, expect)
    except Exception:
        return False


def make_captcha() -> Tuple[str, str, str, int]:
    a = secrets.randbelow(9) + 1
    b = secrets.randbelow(9) + 1
    op = "+" if secrets.randbelow(2) == 0 else "-"
    ans = a + b if op == "+" else a - b
    question = f"{a} {op} {b} = ?"
    capt_id = new_token_id()
    ttl = int(time.time() + 300)
    h = hmac.new((os.getenv("AUTH_SECRET") or "auth-secret").encode(), f"{capt_id}:{ans}:{ttl}".encode(), hashlib.sha256).hexdigest()
    return capt_id, question, h, ttl


def check_captcha(captcha_id: str, answer: str, hmac_hex: str, ttl: int) -> bool:
    try:
        if int(ttl) < now_ts():
            return False
        calc = hmac.new((os.getenv("AUTH_SECRET") or "auth-secret").encode(), f"{captcha_id}:{int(answer)}:{int(ttl)}".encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(calc, hmac_hex)
    except Exception:
        return False

