from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from fastapi import Cookie, Depends, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import and_, select, update

from robot_crawler.db.engine import get_pg_context
from robot_crawler.db.migrations import ensure_schema
from robot_crawler.db.models import EmailTokenModel, LoginLogModel, RefreshTokenModel, UserModel
from robot_crawler.database.auth_utils import (
    issue_access_refresh,
    jwt_decode,
    jwt_encode,
    make_csrf_token,
    now_ts,
    password_strong_enough,
    pbkdf2_hash,
    pbkdf2_verify,
    verify_csrf_token,
)


app = FastAPI(title="Auth Server", version="0.1.0")
PG = get_pg_context(None)
ensure_schema(PG.engine)

AUTH_SECRET = (os.getenv("AUTH_SECRET") or "auth-secret").strip()
COOKIE_SECURE = bool(int(os.getenv("AUTH_COOKIE_SECURE", "0") or "0"))
COOKIE_DOMAIN = os.getenv("AUTH_COOKIE_DOMAIN") or None


def _set_cookie(resp: Response, key: str, val: str, max_age: int, http_only: bool = True):
    resp.set_cookie(
        key=key,
        value=val,
        max_age=max_age,
        path="/",
        httponly=http_only,
        secure=COOKIE_SECURE,
        samesite="lax",
        domain=COOKIE_DOMAIN,
    )


def _clear_cookie(resp: Response, key: str):
    resp.delete_cookie(key=key, path="/", domain=COOKIE_DOMAIN)


class RegisterRequest(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    email: Optional[str] = ""
    password: str = Field(min_length=1, max_length=128)
    confirm_password: str = Field(min_length=1, max_length=128)
    captcha_id: Optional[str] = ""
    captcha_answer: Optional[str] = ""


class LoginRequest(BaseModel):
    login: str
    password: str
    remember_me: bool = False
    csrf_token: Optional[str] = ""


class ForgotRequest(BaseModel):
    email: str


class ResetRequest(BaseModel):
    token: str
    password: str
    confirm_password: str


@app.get("/healthz")
def healthz() -> Dict[str, Any]:
    return {"ok": True}


@app.get("/auth/csrf")
def csrf() -> Dict[str, Any]:
    return {"csrf_token": make_csrf_token(AUTH_SECRET)}


@app.post("/auth/register")
def register(req: RegisterRequest) -> Dict[str, Any]:
    if req.password != req.confirm_password:
        raise HTTPException(status_code=400, detail="password_mismatch")
    if not password_strong_enough(req.password):
        raise HTTPException(status_code=400, detail="weak_password")
    username = req.username.strip()
    if not re.fullmatch(r"[A-Za-z0-9_\-\.]{3,64}", username or ""):
        raise HTTPException(status_code=400, detail="invalid_username")
    email = (req.email or "").strip().lower()
    if email and not re.fullmatch(r"[^@]+@[^@]+\.[^@]+", email):
        raise HTTPException(status_code=400, detail="invalid_email")
    with PG.SessionLocal() as session:
        if email:
            exists = session.scalars(
                select(UserModel).where((UserModel.username == username) | (UserModel.email == email))
            ).first()
        else:
            exists = session.scalars(select(UserModel).where(UserModel.username == username)).first()
        if exists:
            raise HTTPException(status_code=409, detail="user_exists")
        user = UserModel(
            username=username,
            email=(email or None),
            password_hash=pbkdf2_hash(req.password),
            is_active=1,
            is_verified=1,
        )
        session.add(user)
        session.commit()
    return {"ok": True}


@app.get("/auth/verify")
def verify_email(token: str) -> Dict[str, Any]:
    raise HTTPException(status_code=410, detail="email_verification_disabled")


def _lock_window_minutes() -> int:
    return int(os.getenv("AUTH_LOCK_WINDOW_MINUTES", "15") or "15")


def _lock_threshold() -> int:
    return int(os.getenv("AUTH_LOCK_THRESHOLD", "5") or "5")


@app.post("/auth/login")
def login(req: LoginRequest, response: Response, request: Request) -> Dict[str, Any]:
    if req.csrf_token and not verify_csrf_token(req.csrf_token, AUTH_SECRET):
        raise HTTPException(status_code=400, detail="bad_csrf")
    login_key = (req.login or "").strip().lower()
    with PG.SessionLocal() as session:
        user = session.scalars(select(UserModel).where((UserModel.username == login_key) | (UserModel.email == login_key))).first()
        if not user:
            raise HTTPException(status_code=401, detail="invalid_credentials")
        now = datetime.now(timezone.utc)
        if user.locked_until and user.locked_until > now:
            raise HTTPException(status_code=423, detail="locked")
        if not pbkdf2_verify(req.password, user.password_hash):
            user.failed_login_count = (user.failed_login_count or 0) + 1
            if user.failed_login_count >= _lock_threshold():
                user.locked_until = now + timedelta(minutes=_lock_window_minutes())
            session.add(LoginLogModel(user_id=int(user.id), ip=request.client.host if request.client else "", ua=request.headers.get("user-agent") or "", success=0))
            session.add(user)
            session.commit()
            raise HTTPException(status_code=401, detail="invalid_credentials")
        user.failed_login_count = 0
        user.locked_until = None
        user.last_login_at = now
        session.add(LoginLogModel(user_id=int(user.id), ip=request.client.host if request.client else "", ua=request.headers.get("user-agent") or "", success=1))
        session.add(user)
        session.commit()
        access, refresh, exp_a, exp_r, jti = issue_access_refresh(int(user.id), secret=AUTH_SECRET, remember=bool(req.remember_me))
        rt = RefreshTokenModel(user_id=int(user.id), jti=jti, expires_at=datetime.fromtimestamp(exp_r, tz=timezone.utc), revoked=0)
        session.add(rt)
        session.commit()
    _set_cookie(response, "access_token", access, max_age=900, http_only=True)
    _set_cookie(response, "refresh_token", refresh, max_age=60 * 60 * 24 * (30 if req.remember_me else 7), http_only=True)
    _set_cookie(response, "csrf_token", make_csrf_token(AUTH_SECRET), max_age=3600, http_only=False)
    return {"ok": True, "exp": exp_a}


@app.post("/auth/refresh")
def refresh(response: Response, refresh_token: Optional[str] = Cookie(default=None, alias="refresh_token")) -> Dict[str, Any]:
    if not refresh_token:
        raise HTTPException(status_code=401, detail="no_refresh")
    payload = jwt_decode(refresh_token, secret=AUTH_SECRET)
    if not payload or str(payload.get("typ")) != "refresh":
        raise HTTPException(status_code=401, detail="bad_refresh")
    jti = str(payload.get("jti") or "")
    uid = int(payload.get("sub") or 0)
    with PG.SessionLocal() as session:
        rec = session.scalars(select(RefreshTokenModel).where(RefreshTokenModel.jti == jti)).first()
        if not rec or rec.revoked:
            raise HTTPException(status_code=401, detail="revoked")
        access, refresh_new, exp_a, exp_r, jti2 = issue_access_refresh(uid, secret=AUTH_SECRET, remember=False)
        rec.revoked = 1
        session.add(rec)
        session.add(RefreshTokenModel(user_id=uid, jti=jti2, expires_at=datetime.fromtimestamp(exp_r, tz=timezone.utc), revoked=0))
        session.commit()
    _set_cookie(response, "access_token", access, max_age=900, http_only=True)
    _set_cookie(response, "refresh_token", refresh_new, max_age=60 * 60 * 24 * 7, http_only=True)
    _set_cookie(response, "csrf_token", make_csrf_token(AUTH_SECRET), max_age=3600, http_only=False)
    return {"ok": True, "exp": exp_a}


@app.post("/auth/logout")
def logout(response: Response, refresh_token: Optional[str] = Cookie(default=None, alias="refresh_token")) -> Dict[str, Any]:
    if refresh_token:
        payload = jwt_decode(refresh_token, secret=AUTH_SECRET)
        if payload and str(payload.get("typ")) == "refresh":
            jti = str(payload.get("jti") or "")
            with PG.SessionLocal() as session:
                rec = session.scalars(select(RefreshTokenModel).where(RefreshTokenModel.jti == jti)).first()
                if rec:
                    rec.revoked = 1
                    session.add(rec)
                    session.commit()
    _clear_cookie(response, "access_token")
    _clear_cookie(response, "refresh_token")
    _clear_cookie(response, "csrf_token")
    return {"ok": True}


@app.get("/auth/me")
def me(access_token: Optional[str] = Cookie(default=None, alias="access_token")) -> Dict[str, Any]:
    if not access_token:
        raise HTTPException(status_code=401, detail="no_access")
    payload = jwt_decode(access_token, secret=AUTH_SECRET)
    if not payload:
        raise HTTPException(status_code=401, detail="bad_access")
    uid = int(payload.get("sub") or 0)
    with PG.SessionLocal() as session:
        user = session.get(UserModel, uid)
        if not user:
            raise HTTPException(status_code=404, detail="not_found")
        return {"id": int(user.id), "username": user.username, "email": user.email, "is_verified": int(user.is_verified)}


@app.post("/auth/forgot")
def forgot(req: ForgotRequest) -> Dict[str, Any]:
    raise HTTPException(status_code=410, detail="email_reset_disabled")


@app.post("/auth/reset")
def reset(req: ResetRequest) -> Dict[str, Any]:
    raise HTTPException(status_code=410, detail="email_reset_disabled")
