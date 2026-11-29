"""로그인과 권한 — 운영자(ops) · 고객사(studio) · 협력사(partner) 세 역할.

세션: 서명된 쿠키 `cv_sess` = base64url(JSON{r: 역할, i: id, v: 자격 버전, e: 만료}) + "." + HMAC-SHA256.
      서버는 세션 저장소를 두지 않는다(Stateless). 대신 v(자격 버전)를 매 요청 DB 와 비교해서,
      협력사 접근 코드를 재발급하거나 고객사 비밀번호·운영자 비밀번호가 바뀌면 기존 세션이 바로 끊긴다.
      HttpOnly + SameSite=Lax 이고, 다른 출처에서 온 POST 는 main.py 미들웨어가 막는다(로그인 CSRF 포함).
비밀번호: PBKDF2-SHA256 (표준 라이브러리) — 고객사 계정.
협력사 접근 코드: 발급 때 한 번만 보여 주고, 서버에는 HMAC(SESSION_SECRET, 코드) 만 저장한다(코드로 바로 찾기 위해).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass
from typing import Optional

from fastapi import Request

from . import config

COOKIE = "cv_sess"
ROLES = ("ops", "studio", "partner")
LOGIN_PATH = {"ops": "/login/ops", "studio": "/login/studio", "partner": "/login/partner"}
HOME_PATH = {"ops": "/ops", "studio": "/studio", "partner": "/partner"}


# ---------------- 비밀번호 / 접근 코드 ----------------
def hash_password(pw: str, iterations: int = 200_000) -> str:
    salt = secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), iterations).hex()
    return f"pbkdf2${iterations}${salt}${h}"


def verify_password(pw: str, stored: Optional[str]) -> bool:
    try:
        _, it, salt, h = (stored or "").split("$")
        calc = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(it)).hex()
        return hmac.compare_digest(calc, h)
    except ValueError:
        return False


CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 헷갈리는 0/O, 1/I 제외


def new_access_code() -> str:
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(10))
    return f"{raw[:5]}-{raw[5:]}"


def normalize_code(code: str) -> str:
    return "".join(ch for ch in (code or "").upper() if ch in CODE_ALPHABET)


def code_digest(code: str) -> str:
    return hmac.new(config.SESSION_SECRET.encode(), b"partner-code:" + normalize_code(code).encode(), hashlib.sha256).hexdigest()


def safe_equal(a: str, b: str) -> bool:
    return hmac.compare_digest((a or "").encode(), (b or "").encode())


# ---------------- 세션 쿠키 ----------------
@dataclass
class Principal:
    role: str
    id: int            # ops 는 0, studio 는 org.id, partner 는 customer.id
    name: str = ""

    @property
    def home(self) -> str:
        return HOME_PATH[self.role]


def _sign(payload: bytes) -> str:
    return hmac.new(config.SESSION_SECRET.encode(), payload, hashlib.sha256).hexdigest()


def _short(value: str) -> str:
    return hashlib.sha256(("v:" + value).encode()).hexdigest()[:16]


def credential_version(role: str, ident: int) -> Optional[str]:
    """지금 DB 의 자격 상태에서 나오는 버전. 코드 재발급·비밀번호 변경·계정 삭제 시 바뀌거나 None 이 된다."""
    if role == "ops":
        return _short(config.OPS_USER + "\n" + config.OPS_PASSWORD) if config.OPS_PASSWORD else None
    from .db import Customer, Org, SessionLocal  # 순환 import 방지
    with SessionLocal() as db:
        if role == "studio":
            o = db.get(Org, ident)
            return _short(o.password_hash) if o else None
        c = db.get(Customer, ident)
        return _short(c.access_code_hmac) if c and c.access_code_hmac else None


def make_cookie(role: str, ident: int, name: str, version: str) -> str:
    payload = base64.urlsafe_b64encode(json.dumps(
        {"r": role, "i": ident, "n": name, "v": version, "e": int(time.time()) + config.SESSION_HOURS * 3600},
        ensure_ascii=False).encode()).decode().rstrip("=")
    return payload + "." + _sign(payload.encode())


def read_cookie(value: Optional[str], check_version: bool = True) -> Optional[Principal]:
    try:
        if not value or "." not in value:
            return None
        payload, sig = value.rsplit(".", 1)
        if not hmac.compare_digest(_sign(payload.encode()).encode(), sig.encode("utf-8", "ignore")):
            return None
        d = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if d.get("r") not in ROLES or int(d.get("e", 0)) < time.time():
            return None
        p = Principal(role=d["r"], id=int(d["i"]), name=str(d.get("n", "")))
        if check_version and (not d.get("v") or d["v"] != credential_version(p.role, p.id)):
            return None  # 코드 재발급·비밀번호 변경·계정 삭제 뒤의 옛 세션
        return p
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def set_login(resp, role: str, ident: int, name: str) -> None:
    resp.set_cookie(COOKIE, make_cookie(role, ident, name, credential_version(role, ident) or ""), httponly=True,
                    samesite="lax", secure=config.COOKIE_SECURE, max_age=config.SESSION_HOURS * 3600, path="/")


def clear_login(resp) -> None:
    resp.delete_cookie(COOKIE, path="/")


def current(request: Request) -> Optional[Principal]:
    return read_cookie(request.cookies.get(COOKIE))


class AuthError(Exception):
    """로그인 필요(401) 또는 권한 없음(403). 화면 요청은 로그인 페이지로, API 는 JSON 으로 응답한다."""

    def __init__(self, status: int, roles: tuple, detail: str):
        self.status, self.roles, self.detail = status, roles, detail


def require(*roles: str):
    """FastAPI 의존성: 허용 역할 중 하나로 로그인해 있어야 한다."""
    def dep(request: Request) -> Principal:
        p = current(request)
        if p is None:
            raise AuthError(401, roles, "로그인이 필요합니다")
        if p.role not in roles:
            raise AuthError(403, roles, "이 화면을 쓸 권한이 없습니다")
        return p
    return dep
