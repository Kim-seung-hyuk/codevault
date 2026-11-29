"""CodeVault 웹 + API (Stateless FastAPI). 상태는 PostgreSQL 과 S3 에만 둔다.

인터페이스 세 개 (역할마다 화면·API 를 나누고, 서버가 모든 요청에서 역할과 소유권을 검사한다)
  /ops      운영자 콘솔  — CodeVault 운영자. 고객사 계정 생성, 전체 작업·실패·mark 사용량·시스템 상태. 고객사의 협력사 이름이나 빌드 파일은 보지 않는다
  /studio   고객사 콘솔  — 게임을 올리는 회사(예: 픽셀웍스). 협력사 등록·접근 코드 발급, 업로드, 작업, 나란히 플레이, 유출 검사, 공급 중단. 자기 회사 데이터만
  /partner  협력사 포털  — 빌드를 받아 가는 회사. 자기 빌드만 보고 다운로드·플레이
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlparse
from typing import List, Optional

from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from . import config
from .auth import (LOGIN_PATH, AuthError, Principal, clear_login, code_digest, current, hash_password,
                   new_access_code, require, safe_equal, set_login, verify_password)
from .db import Customer, Job, Mark, Org, SessionLocal, allocate_mark_ids, get_db, init_db, utcnow
from .storage import put_json, store, verify_local_sig

log = logging.getLogger("codevault")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

APP_DIR = Path(__file__).parent
# API 문서(/docs)는 로컬 데모에서만 연다 — 서버에서는 공개 주소 목록을 노출하지 않는다
app = FastAPI(title="CodeVault", version="1.1.0", docs_url="/docs" if config.LOCAL_DEMO else None,
              redoc_url=None, openapi_url="/openapi.json" if config.LOCAL_DEMO else None)
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
templates = Jinja2Templates(directory=APP_DIR / "templates")
templates.env.globals.update(cfg=config)

STUDIO = require("studio")
PARTNER = require("partner")
OPS = require("ops")


@app.on_event("startup")
def _startup() -> None:
    if not config.SESSION_SECRET:
        raise RuntimeError("SESSION_SECRET 이 없습니다 — /etc/codevault.env 에 무작위 값을 넣으세요 (infra/deploy.sh 가 자동 생성)")
    init_db()
    if not config.OPS_PASSWORD:
        log.warning("OPS_PASSWORD 가 없어 운영자 로그인이 꺼져 있습니다 (/etc/codevault.env 에 OPS_USER/OPS_PASSWORD 설정)")
    log.info("storage=%s processor=%s db=%s", config.STORAGE_MODE, config.PROCESSOR_MODE,
             config.DATABASE_URL.split("@")[-1])


# 다른 출처(사이트)에서 온 상태 변경 요청 차단 — 로그인 CSRF 포함. 브라우저는 교차 출처 POST 에 Origin 을 붙인다.
# 예외: Lambda 콜백(HMAC 서명), 로컬 S3 대역(URL 서명) — 둘 다 자체 서명으로 검증한다.
@app.middleware("http")
async def _same_origin_only(request: Request, call_next):
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and not (
            request.url.path == "/api/internal/lambda-callback" or request.url.path.startswith("/local-s3/")):
        src = request.headers.get("origin") or request.headers.get("referer")
        if src and urlparse(src).netloc != request.headers.get("host", ""):
            return JSONResponse({"detail": "다른 출처에서 온 요청은 받지 않습니다"}, status_code=403)
    return await call_next(request)


@app.exception_handler(AuthError)
async def _auth_error(request: Request, exc: AuthError):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status)
    if exc.status == 401:
        if len(exc.roles) > 1:  # 다운로드·플레이처럼 여러 역할이 쓰는 주소: 어느 로그인인지 모르니 첫 화면으로
            return RedirectResponse("/?expired=1", status_code=303)
        return RedirectResponse(f"{LOGIN_PATH[exc.roles[0]]}?next={request.url.path}", status_code=303)
    return render(request, "denied.html", {"detail": exc.detail}, status_code=403)


def render(request: Request, name: str, ctx: Optional[dict] = None, status_code: int = 200):
    ctx = dict(ctx or {})
    ctx.setdefault("me", current(request))
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def safe_next(nxt: Optional[str], role: str) -> str:
    prefix = {"ops": "/ops", "studio": "/studio", "partner": "/partner"}[role]
    return nxt if nxt and nxt.startswith(prefix) and "//" not in nxt else prefix


def node_env() -> dict:
    env = dict(os.environ)
    env.update({
        "WM_SECRET": config.WM_SECRET,
        "CALLBACK_SECRET": config.CALLBACK_SECRET,
        "CALLBACK_URL": f"{config.INTERNAL_BASE_URL}/api/internal/lambda-callback",
        "STORAGE_MODE": config.STORAGE_MODE,
        "LOCAL_STORAGE_DIR": str(config.LOCAL_STORAGE_DIR),
        "BUCKET": config.BUCKET,
        "AWS_REGION": config.AWS_REGION,
    })
    return env


# ======================================================================
# 로그인 / 로그아웃
# ======================================================================
# 로그인 실패 제한: IP 마다 10분에 10번까지 (워커 프로세스별 메모리 — 데모 규모용. 실서비스는 Redis/WAF)
_FAIL_LOCK = threading.Lock()
_FAILS: dict = {}
FAIL_LIMIT, FAIL_WINDOW = 10, 600
_DUMMY_HASH = hash_password("timing-equalizer")  # 없는 로그인 ID 도 같은 시간이 걸리게


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def _too_many_failures(request: Request) -> bool:
    now = time.time()
    with _FAIL_LOCK:
        hits = [t for t in _FAILS.get(_client_ip(request), []) if now - t < FAIL_WINDOW]
        _FAILS[_client_ip(request)] = hits
        return len(hits) >= FAIL_LIMIT


def _record_failure(request: Request) -> None:
    with _FAIL_LOCK:
        _FAILS.setdefault(_client_ip(request), []).append(time.time())


def _login_blocked(role: str):
    return RedirectResponse(f"/login/{role}?err=locked", status_code=303)


@app.get("/", response_class=HTMLResponse)
def page_landing(request: Request):
    me = current(request)
    if me:
        return RedirectResponse(me.home, status_code=303)
    return render(request, "landing.html")


@app.get("/login/{role}", response_class=HTMLResponse)
def page_login(request: Request, role: str, next: Optional[str] = None, err: Optional[str] = None):
    if role not in LOGIN_PATH:
        raise HTTPException(404)
    return render(request, "login.html", {"role": role, "next": next or "", "err": err})


@app.post("/login/studio")
def login_studio(request: Request, login: str = Form(...), password: str = Form(...), next: str = Form(""),
                 db: Session = Depends(get_db)):
    if _too_many_failures(request):
        return _login_blocked("studio")
    org = db.scalar(select(Org).where(Org.login == login.strip().lower()))
    ok = verify_password(password, org.password_hash if org else _DUMMY_HASH)
    if not org or not ok:
        _record_failure(request)
        return RedirectResponse("/login/studio?err=1", status_code=303)
    resp = RedirectResponse(safe_next(next, "studio"), status_code=303)
    set_login(resp, "studio", org.id, org.name)
    return resp


@app.post("/login/partner")
def login_partner(request: Request, code: str = Form(...), next: str = Form(""), db: Session = Depends(get_db)):
    if _too_many_failures(request):
        return _login_blocked("partner")
    c = db.scalar(select(Customer).where(Customer.access_code_hmac == code_digest(code)))
    if not c:
        _record_failure(request)
        return RedirectResponse("/login/partner?err=1", status_code=303)
    resp = RedirectResponse(safe_next(next, "partner"), status_code=303)
    set_login(resp, "partner", c.id, c.name)
    return resp


@app.post("/login/ops")
def login_ops(request: Request, user: str = Form(...), password: str = Form(...), next: str = Form("")):
    if _too_many_failures(request):
        return _login_blocked("ops")
    if not config.OPS_PASSWORD or not (safe_equal(user, config.OPS_USER) and safe_equal(password, config.OPS_PASSWORD)):
        _record_failure(request)
        return RedirectResponse("/login/ops?err=1", status_code=303)
    resp = RedirectResponse(safe_next(next, "ops"), status_code=303)
    set_login(resp, "ops", 0, "운영자")
    return resp


@app.post("/logout")  # POST 만 — 다른 페이지의 <img> 로 로그아웃시키지 못하게
def logout():
    resp = RedirectResponse("/", status_code=303)
    clear_login(resp)
    return resp


@app.get("/api/me")
def api_me(request: Request):
    me = current(request)
    return {"role": me.role, "id": me.id, "name": me.name} if me else {"role": None}


# ======================================================================
# 소유권 검사
# ======================================================================
def own_job(db: Session, me: Principal, job_id: str) -> Job:
    j = db.get(Job, job_id)
    if not j or j.org_id != me.id:
        raise HTTPException(404)  # 다른 고객사 작업은 있는지조차 알리지 않는다
    return j


def own_customer(db: Session, me: Principal, customer_id: int) -> Customer:
    c = db.get(Customer, customer_id)
    if not c or c.org_id != me.id:
        raise HTTPException(404)
    return c


def mark_for(db: Session, me: Principal, mark_id: int) -> Mark:
    """빌드 접근: 그 빌드를 발급한 고객사, 또는 그 빌드를 받은 협력사만."""
    m = db.get(Mark, mark_id)
    if not m:
        raise HTTPException(404)
    if me.role == "studio" and m.job.org_id == me.id:
        return m
    if me.role == "partner" and m.customer_id == me.id:
        return m
    raise HTTPException(404)


# ======================================================================
# 협력사(customers) — 고객사 콘솔
# ======================================================================
class CustomerIn(BaseModel):
    name: str
    role: str = ""
    contact: str = ""
    nda_ref: str = ""


def customer_dict(c: Customer) -> dict:
    return {"id": c.id, "name": c.name, "role": c.role, "contact": c.contact, "nda_ref": c.nda_ref,
            "builds": len(c.marks), "code_issued_at": c.code_issued_at.isoformat() + "Z" if c.code_issued_at else None}


def issue_code(c: Customer) -> str:
    code = new_access_code()
    c.access_code_hmac, c.code_issued_at = code_digest(code), utcnow()
    return code


@app.get("/api/customers")
def api_customers(me: Principal = Depends(STUDIO), db: Session = Depends(get_db)):
    return [customer_dict(c) for c in db.scalars(select(Customer).where(Customer.org_id == me.id).order_by(Customer.id))]


def create_customer(db: Session, me: Principal, body: CustomerIn) -> tuple:
    name = body.name.strip()
    if not name:
        raise HTTPException(400, "이름이 비어 있음")
    if db.scalar(select(Customer).where(Customer.name == name, Customer.org_id == me.id)):
        raise HTTPException(409, "이미 등록된 이름")  # 고객사 안에서만 중복 검사 (다른 고객사의 협력사 이름은 알 수 없음)
    c = Customer(org_id=me.id, name=name, role=body.role.strip(), contact=body.contact.strip(), nda_ref=body.nda_ref.strip())
    code = issue_code(c)
    db.add(c)
    db.commit()
    return c, code


@app.post("/api/customers", status_code=201)
def api_create_customer(body: CustomerIn, me: Principal = Depends(STUDIO), db: Session = Depends(get_db)):
    c, code = create_customer(db, me, body)
    return {**customer_dict(c), "access_code": code}  # 접근 코드는 이 응답에서만 볼 수 있다


@app.post("/api/customers/{customer_id}/code")
def api_reissue_code(customer_id: int, me: Principal = Depends(STUDIO), db: Session = Depends(get_db)):
    c = own_customer(db, me, customer_id)
    code = issue_code(c)
    db.commit()
    return {"id": c.id, "access_code": code}


@app.post("/studio/partners", response_class=HTMLResponse)
def form_create_partner(request: Request, name: str = Form(...), role: str = Form(""), contact: str = Form(""),
                        nda_ref: str = Form(""), me: Principal = Depends(STUDIO), db: Session = Depends(get_db)):
    try:
        c, code = create_customer(db, me, CustomerIn(name=name, role=role, contact=contact, nda_ref=nda_ref))
    except HTTPException as e:
        return RedirectResponse(f"/studio?err={e.detail}", status_code=303)
    return render(request, "partner_code.html", {"c": c, "code": code, "new": True})


@app.post("/studio/partners/{customer_id}/code", response_class=HTMLResponse)
def form_reissue_code(request: Request, customer_id: int, me: Principal = Depends(STUDIO), db: Session = Depends(get_db)):
    c = own_customer(db, me, customer_id)
    code = issue_code(c)
    db.commit()
    return render(request, "partner_code.html", {"c": c, "code": code, "new": False})


# ======================================================================
# 작업(jobs): presigned 업로드 → (Lambda | inline) → 콜백 — 고객사 콘솔
# ======================================================================
class JobIn(BaseModel):
    customer_ids: List[int]
    filename: str = "game.zip"


def job_dict(j: Job) -> dict:
    return {
        "id": j.id, "status": j.status, "filename": j.filename, "game_title": j.game_title, "error": j.error,
        "created_at": j.created_at.isoformat() + "Z", "updated_at": j.updated_at.isoformat() + "Z",
        "analysis": (j.result or {}).get("analysis"), "elapsed_ms": (j.result or {}).get("elapsed_ms"),
        "builds": [{
            "mark_id": m.mark_id, "customer": m.customer.name, "role": m.customer.role,
            "ready": bool(m.zip_key), "sha256": m.sha256, "size": m.size,
            "revoked": m.revoked_at is not None,
            "download_url": f"/builds/{m.mark_id}/download" if m.zip_key else None,
            "play_url": f"/play/{m.mark_id}/" if m.files_prefix else None,
        } for m in j.marks],
    }


@app.post("/api/jobs", status_code=201)
def api_create_job(body: JobIn, me: Principal = Depends(STUDIO), db: Session = Depends(get_db)):
    ids = list(dict.fromkeys(body.customer_ids))
    if not ids:
        raise HTTPException(400, "협력사를 1곳 이상 선택해야 함")
    customers = db.scalars(select(Customer).where(Customer.id.in_(ids), Customer.org_id == me.id)).all()
    if len(customers) != len(ids):
        raise HTTPException(400, "이 고객사의 협력사가 아닌 id 포함")
    if not body.filename.lower().endswith(".zip"):
        raise HTTPException(400, "게임 패키지는 .zip (index.html, game.js, manifest.json)")
    job = Job(org_id=me.id, filename=os.path.basename(body.filename), upload_key="")
    db.add(job)
    db.flush()
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(727002)"))  # mark_id 할당을 한 번에 하나씩 (커밋까지 유지)
    try:
        mark_ids = allocate_mark_ids(db, len(customers))
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    by_id = {c.id: c for c in customers}
    builds = []
    for mid, cid in zip(mark_ids, ids):
        db.add(Mark(mark_id=mid, customer_id=cid, job_id=job.id))
        builds.append({"mark_id": mid, "label": by_id[cid].name})
    job.upload_key = f"uploads/{job.id}/game.zip"
    # Lambda 가 읽을 작업 명세 — 협력사 이름 대신 라벨만 (산출물 zip 파일명에 사용)
    put_json(f"jobs/{job.id}/spec.json", {"job_id": job.id, "builds": [
        {"mark_id": b["mark_id"], "label": f"build-{b['mark_id']}"} for b in builds]})
    db.commit()
    upload = store().presign_put(job.upload_key, "application/zip")
    return {"job_id": job.id, "upload": upload, "marks": builds, "processor": config.PROCESSOR_MODE}


def run_inline(job_id: str, key: str) -> None:
    """IAM 역할/Lambda 가 없을 때의 대안이자 로컬 데모 경로: 같은 Lambda 코드를 EC2 에서 node 로 실행."""
    cmd = [config.NODE_BIN, str(config.LAMBDA_DIR / "local-invoke.js"), key]
    try:
        r = subprocess.run(cmd, env=node_env(), capture_output=True, text=True, timeout=120, encoding="utf-8")
        log.info("inline worker job=%s rc=%s\n%s%s", job_id, r.returncode, r.stdout[-2000:], r.stderr[-2000:])
        if r.returncode != 0:
            with SessionLocal() as db:
                j = db.get(Job, job_id)
                if j and j.status not in ("DONE", "FAILED"):
                    j.status, j.error = "FAILED", (r.stderr or r.stdout)[-500:]
                    db.commit()
    except Exception as e:  # noqa: BLE001
        log.exception("inline worker 실패")
        with SessionLocal() as db:
            j = db.get(Job, job_id)
            if j:
                j.status, j.error = "FAILED", str(e)
                db.commit()


@app.post("/api/jobs/{job_id}/uploaded")
def api_job_uploaded(job_id: str, bg: BackgroundTasks, me: Principal = Depends(STUDIO), db: Session = Depends(get_db)):
    """브라우저가 presigned PUT 완료 후 호출. lambda 모드에서는 상태 표시용, inline 모드에서는 처리 시작."""
    j = own_job(db, me, job_id)
    if not store().exists(j.upload_key):
        raise HTTPException(409, "업로드된 객체가 없음")
    if j.status == "PENDING_UPLOAD":
        j.status = "UPLOADED"
        db.commit()
    if config.PROCESSOR_MODE == "inline" and j.status in ("UPLOADED", "FAILED"):
        bg.add_task(run_inline, j.id, j.upload_key)
    return {"ok": True, "status": j.status}


@app.get("/api/jobs")
def api_jobs(me: Principal = Depends(STUDIO), db: Session = Depends(get_db)):
    q = select(Job).where(Job.org_id == me.id).order_by(Job.created_at.desc()).limit(50)
    return [job_dict(j) for j in db.scalars(q)]


@app.get("/api/jobs/{job_id}")
def api_job(job_id: str, me: Principal = Depends(STUDIO), db: Session = Depends(get_db)):
    return job_dict(own_job(db, me, job_id))


@app.post("/api/internal/lambda-callback")
async def lambda_callback(request: Request, db: Session = Depends(get_db)):
    body = await request.body()
    ts = request.headers.get("X-CV-Timestamp", "0")
    sig = request.headers.get("X-CV-Signature", "")
    expect = hmac.new(config.CALLBACK_SECRET.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    try:
        fresh = abs(time.time() - int(ts or 0)) <= 300
    except ValueError:
        fresh = False
    if not hmac.compare_digest(expect, sig) or not fresh:
        log.warning("콜백 서명 불일치/만료")
        raise HTTPException(401, "bad signature")
    p = json.loads(body)
    j = db.get(Job, p.get("job_id"))
    if not j:
        raise HTTPException(404, "unknown job")
    status = p.get("status")
    if status == "PROCESSING":
        if j.status not in ("DONE",):
            j.status = "PROCESSING"
    elif status == "DONE":
        j.status, j.error = "DONE", None
        j.result = {"analysis": p.get("analysis"), "elapsed_ms": p.get("elapsed_ms"), "game": p.get("game"),
                    "references": p.get("references")}  # L8 시맨틱 지문 검출용 원본 데이터 표
        g = p.get("game") or {}
        j.game_title, j.game_name = g.get("title"), g.get("name")
        marks = {m.mark_id: m for m in j.marks}
        for b in p.get("builds", []):
            m = marks.get(b["mark_id"])
            if m:
                m.zip_key, m.files_prefix, m.sha256, m.size = b["zip_key"], b["files_prefix"], b["sha256"], b.get("size")
    elif status == "FAILED":
        if j.status != "DONE":
            j.status = "PROCESSING" if p.get("retrying") else "FAILED"
            j.error = (p.get("error") or "") + (" (Lambda 재시도 대기)" if p.get("retrying") else "")
    db.commit()
    return {"ok": True}


# ======================================================================
# 빌드 다운로드 / 플레이 (고객사·해당 협력사) / 공급 중단 (고객사)
# ======================================================================
@app.get("/builds/{mark_id}/download")
def download_build(mark_id: int, me: Principal = Depends(require("studio", "partner")), db: Session = Depends(get_db)):
    m = mark_for(db, me, mark_id)
    if not m.zip_key:
        raise HTTPException(404)
    if m.revoked_at:
        raise HTTPException(410, "공급 중단된 빌드")
    fname = f"{m.job.game_name or 'game'}-build{m.mark_id}.zip"  # S3 Content-Disposition 은 ASCII 로
    return RedirectResponse(store().presign_get(m.zip_key, fname), status_code=302)


@app.post("/studio/builds/{mark_id}/revoke")
def revoke_build(mark_id: int, back: str = Form("/studio"), me: Principal = Depends(STUDIO), db: Session = Depends(get_db)):
    m = mark_for(db, me, mark_id)
    m.revoked_at = None if m.revoked_at else utcnow()
    db.commit()
    return RedirectResponse(back if back.startswith("/studio") and "//" not in back else "/studio", status_code=303)


@app.get("/play/{mark_id}/{path:path}")
def play_file(mark_id: int, path: str, me: Principal = Depends(require("studio", "partner")), db: Session = Depends(get_db)):
    m = mark_for(db, me, mark_id)
    if not m.files_prefix:
        raise HTTPException(404)
    if me.role == "partner" and m.revoked_at:
        raise HTTPException(410, "공급 중단된 빌드")
    path = path or ((m.job.result or {}).get("game") or {}).get("entry") or "index.html"
    if ".." in path or path.startswith("/"):
        raise HTTPException(400)
    try:
        data = store().get(m.files_prefix + path)
    except Exception:
        raise HTTPException(404, "파일 없음 (수명주기로 만료되었을 수 있음)")
    ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
    if ctype.startswith("text/") or ctype.endswith("javascript"):
        ctype += "; charset=utf-8"
    return Response(data, media_type=ctype, headers={"Cache-Control": "no-store"})


# ======================================================================
# 로컬 모드 presigned URL 흉내 (S3 대역) — 서명 자체가 권한이라 로그인과 무관
# ======================================================================
@app.put("/local-s3/{key:path}")
async def local_put(key: str, request: Request, exp: int = 0, sig: str = ""):
    if config.STORAGE_MODE != "local" or not verify_local_sig("PUT", key, exp, sig):
        raise HTTPException(403, "bad or expired signature")
    data = await request.body()
    if len(data) > config.MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(413)
    store().put(key, data, request.headers.get("content-type", "application/octet-stream"))
    return Response(status_code=200)


@app.get("/local-s3/{key:path}")
def local_get(key: str, exp: int = 0, sig: str = "", filename: Optional[str] = None):
    if config.STORAGE_MODE != "local" or not verify_local_sig("GET", key, exp, sig):
        raise HTTPException(403, "bad or expired signature")
    p = store().local_path(key)
    if not p.is_file():
        raise HTTPException(404)
    return FileResponse(p, filename=filename or p.name)


@app.get("/samples/{name}")
def sample_zip(name: str, me: Principal = Depends(STUDIO)):
    p = (config.SAMPLES_DIR / name).resolve()
    if p.parent != config.SAMPLES_DIR.resolve() or not p.is_file() or p.suffix != ".zip":
        raise HTTPException(404)
    return FileResponse(p, media_type="application/zip", filename=name)


def list_samples() -> list:
    if not config.SAMPLES_DIR.is_dir():
        return []
    return sorted(p.name for p in config.SAMPLES_DIR.glob("*.zip"))


# ======================================================================
# 유출본 검사 — 고객사 콘솔. 자기 회사가 발급한 빌드만 지목한다
# ======================================================================
def collect_references(db: Session, org_id: int) -> list:
    """이 고객사의 완료된 작업들의 L8 원본 레퍼런스 (같은 내용은 하나로)"""
    seen, out = set(), []
    for j in db.scalars(select(Job).where(Job.status == "DONE", Job.org_id == org_id)):
        for ref in ((j.result or {}).get("references") or {}).values():
            key = json.dumps(ref, sort_keys=True)
            if key not in seen:
                seen.add(key)
                out.append(ref)
    return out


def org_mark(db: Session, org_id: int, mark_id) -> Optional[Mark]:
    m = db.get(Mark, mark_id) if mark_id else None
    return m if m and m.job.org_id == org_id else None


def build_info(m: Mark) -> dict:
    return {"mark_id": m.mark_id, "job_id": m.job_id, "game": m.job.game_title,
            "issued_at": m.created_at.isoformat() + "Z", "revoked": m.revoked_at is not None, "sha256": m.sha256}


def analyze_leak(data: bytes, filename: str, db: Session, org_id: int) -> dict:
    with tempfile.NamedTemporaryFile(delete=False, suffix=Path(filename).suffix or ".bin") as tf:
        tf.write(data)
        tmp = tf.name
    with tempfile.NamedTemporaryFile("w", delete=False, suffix=".json", encoding="utf-8") as rf:
        json.dump(collect_references(db, org_id), rf)
        refs = rf.name
    try:
        r = subprocess.run([config.NODE_BIN, str(config.LAMBDA_DIR / "extract-cli.js"), tmp, filename, "--refs", refs],
                           env=node_env(), capture_output=True, text=True, timeout=120, encoding="utf-8")
    finally:
        os.unlink(tmp)
        os.unlink(refs)
    if r.returncode != 0:
        raise HTTPException(500, "추출기 실행 실패: " + r.stderr[-300:])
    rep = json.loads(r.stdout)
    sha = hashlib.sha256(data).hexdigest()
    rep.update({"filename": filename, "bytes": len(data), "sha256": sha})

    exact = db.scalar(select(Mark).join(Job).where(Mark.sha256 == sha, Job.org_id == org_id))
    rep["exact_build"] = exact.mark_id if exact else None

    if rep.get("kind") == "image":
        # 스크린샷: 캔버스마다 따로 판정 (나란히 플레이 화면이면 여러 빌드가 한 장에 있을 수 있음)
        for c in rep.get("canvases", []):
            m = org_mark(db, org_id, c.get("markId"))
            c["customer"] = m.customer.name if m else None
            c["registered"] = m is not None
        traced = [c for c in rep.get("canvases", []) if c.get("registered")]
        names = list(dict.fromkeys(c["customer"] for c in traced))  # 화면 왼쪽→오른쪽 순서
        if len(names) == 1:
            m = org_mark(db, org_id, traced[0]["markId"])
            rep["verdict"] = "TRACED"
            rep["customer"] = customer_dict(m.customer)
            rep["build"] = build_info(m)
            rep["headline"] = f"{m.customer.name} 경로, 서명 검증 통과 (화면 출력 지문)"
        elif len(names) > 1:
            rep["verdict"] = "MULTIPLE"
            rep["headline"] = f"한 장에 빌드 {len(traced)}개: " + ", ".join(names)
        elif rep.get("canvases"):
            rep["verdict"] = "NONE"
            rep["headline"] = "화면 지문을 읽지 못함 — 어느 협력사도 지목하지 않음"
        else:
            rep["verdict"] = "NONE"
            rep["headline"] = "화면 지문 없음 — 어느 협력사도 지목하지 않음"
        rep["confidence_text"] = "중간 — 화면 출력 지문 1개 층(8비트 태그)으로 검증" if traced else "없음"
        rep["chance_text"] = "약 1/256" if traced else None
        return rep

    mark = org_mark(db, org_id, rep.get("markId"))
    if rep["decision"] == "IDENTIFIED" and mark is None:
        rep["verdict"] = "UNREGISTERED"
        rep["headline"] = "서명은 맞지만 이 계정에 등록된 빌드가 아님 — 지목하지 않음"
    elif rep["decision"] == "IDENTIFIED":
        rep["verdict"] = "TRACED"
        rep["customer"] = customer_dict(mark.customer)
        rep["build"] = build_info(mark)
        rep["headline"] = f"{mark.customer.name} 경로, 서명 검증 통과"
    elif rep["decision"] == "CONFLICT":
        rep["verdict"] = "CONFLICT"
        rep["headline"] = "층마다 다른 표식이 나옴 — 지목하지 않음 (의도적 조작 또는 짜깁기 의심)"
    else:
        rep["verdict"] = "NONE"
        rep["headline"] = "표식 없음 — 어느 협력사도 지목하지 않음"
    conf = rep.get("confidence")
    rep["confidence_text"] = {
        "HIGH": "높음 — 독립된 여러 층이 같은 표식을 가리킴",
        "MEDIUM": "중간 — 1개 층의 HMAC 태그만 검증됐거나 반대 층이 있음 (추가 증거와 함께 판단)",
    }.get(conf, "없음")
    if rep.get("chanceMatch"):
        rep["chance_text"] = f"약 1/{round(1 / rep['chanceMatch']):,}"
    return rep


@app.post("/api/leak")
async def api_leak(file: UploadFile = File(...), me: Principal = Depends(STUDIO), db: Session = Depends(get_db)):
    data = await file.read()
    return analyze_leak(data, file.filename or "leak.js", db, me.id)


@app.post("/studio/leak", response_class=HTMLResponse)
async def leak_report(request: Request, file: UploadFile = File(...), me: Principal = Depends(STUDIO), db: Session = Depends(get_db)):
    data = await file.read()
    if not data:
        return RedirectResponse("/studio/leak?err=empty", status_code=303)
    rep = analyze_leak(data, file.filename or "leak.js", db, me.id)
    return render(request, "leak_report.html", {"r": rep})


# ======================================================================
# 고객사 콘솔 화면
# ======================================================================
@app.get("/studio", response_class=HTMLResponse)
def page_studio(request: Request, err: Optional[str] = None, me: Principal = Depends(STUDIO), db: Session = Depends(get_db)):
    customers = db.scalars(select(Customer).where(Customer.org_id == me.id).order_by(Customer.id)).all()
    jobs = db.scalars(select(Job).where(Job.org_id == me.id).order_by(Job.created_at.desc()).limit(20)).all()
    return render(request, "studio_home.html", {"customers": customers, "jobs": jobs, "err": err})


@app.get("/studio/jobs/new", response_class=HTMLResponse)
def page_new_job(request: Request, me: Principal = Depends(STUDIO), db: Session = Depends(get_db)):
    customers = db.scalars(select(Customer).where(Customer.org_id == me.id).order_by(Customer.id)).all()
    return render(request, "job_new.html", {"customers": customers, "samples": list_samples()})


@app.get("/studio/jobs/{job_id}", response_class=HTMLResponse)
def page_job(request: Request, job_id: str, me: Principal = Depends(STUDIO), db: Session = Depends(get_db)):
    j = own_job(db, me, job_id)
    return render(request, "job.html", {"j": j, "jd": job_dict(j)})


@app.get("/studio/jobs/{job_id}/play", response_class=HTMLResponse)
def page_play(request: Request, job_id: str, me: Principal = Depends(STUDIO), db: Session = Depends(get_db)):
    return render(request, "play.html", {"j": own_job(db, me, job_id)})


@app.get("/studio/leak", response_class=HTMLResponse)
def page_leak(request: Request, err: Optional[str] = None, me: Principal = Depends(STUDIO)):
    return render(request, "leak.html", {"err": err})


# ======================================================================
# 협력사 포털
# ======================================================================
def partner_builds(db: Session, me: Principal) -> list:
    q = select(Mark).join(Job).where(Mark.customer_id == me.id, Job.status == "DONE").order_by(Mark.created_at.desc())
    return [{
        "mark_id": m.mark_id, "game": m.job.game_title or m.job.filename, "issued_at": m.created_at.isoformat() + "Z",
        "org": m.job.org.name if m.job.org else "", "size": m.size, "sha256": m.sha256,
        "revoked": m.revoked_at is not None,
        "download_url": None if m.revoked_at else f"/builds/{m.mark_id}/download",
        "play_url": None if m.revoked_at else f"/play/{m.mark_id}/",
    } for m in db.scalars(q)]


@app.get("/api/partner/builds")
def api_partner_builds(me: Principal = Depends(PARTNER), db: Session = Depends(get_db)):
    return partner_builds(db, me)


@app.get("/partner", response_class=HTMLResponse)
def page_partner(request: Request, me: Principal = Depends(PARTNER), db: Session = Depends(get_db)):
    c = db.get(Customer, me.id)
    return render(request, "partner_home.html", {"c": c, "builds": partner_builds(db, me)})


@app.get("/partner/builds/{mark_id}", response_class=HTMLResponse)
def page_partner_play(request: Request, mark_id: int, me: Principal = Depends(PARTNER), db: Session = Depends(get_db)):
    m = mark_for(db, me, mark_id)
    if m.revoked_at:
        return render(request, "denied.html", {"detail": "공급이 중단된 빌드입니다. 발급한 고객사에 문의하세요."}, status_code=410)
    return render(request, "partner_play.html", {"m": m})


# ======================================================================
# 운영자 콘솔 — 서비스 전체 현황. 고객사의 협력사 이름·빌드 파일은 보지 않는다
# ======================================================================
LOGIN_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,30}$")


def ops_summary(db: Session) -> dict:
    by_status = dict(db.execute(select(Job.status, func.count()).group_by(Job.status)).all())
    orgs = []
    for o in db.scalars(select(Org).order_by(Org.id)):
        orgs.append({
            "id": o.id, "name": o.name, "login": o.login, "created_at": o.created_at.isoformat() + "Z",
            "partners": db.scalar(select(func.count()).select_from(Customer).where(Customer.org_id == o.id)),
            "jobs": db.scalar(select(func.count()).select_from(Job).where(Job.org_id == o.id)),
            "builds": db.scalar(select(func.count()).select_from(Mark).join(Job).where(Job.org_id == o.id)),
        })
    recent = [{
        "id": j.id, "org": j.org.name if j.org else "—", "status": j.status, "game": j.game_title or j.filename,
        "builds": len(j.marks), "elapsed_ms": (j.result or {}).get("elapsed_ms"), "error": j.error,
        "created_at": j.created_at.isoformat() + "Z",
    } for j in db.scalars(select(Job).order_by(Job.created_at.desc()).limit(30))]
    used = db.scalar(select(func.count()).select_from(Mark)) or 0
    return {
        "jobs_by_status": by_status, "orgs": orgs, "recent_jobs": recent,
        "failed": [j for j in recent if j["status"] == "FAILED"],
        "marks": {"used": used, "capacity": 255, "revoked": db.scalar(select(func.count()).select_from(Mark).where(Mark.revoked_at.is_not(None)))},
        "system": {"storage": config.STORAGE_MODE, "processor": config.PROCESSOR_MODE, "bucket": config.BUCKET or "(로컬 폴더)",
                   "region": config.AWS_REGION, "db": config.DATABASE_URL.split(":", 1)[0]},
    }


@app.get("/api/ops/summary")
def api_ops_summary(me: Principal = Depends(OPS), db: Session = Depends(get_db)):
    return ops_summary(db)


@app.get("/ops", response_class=HTMLResponse)
def page_ops(request: Request, err: Optional[str] = None, ok: Optional[str] = None, me: Principal = Depends(OPS),
             db: Session = Depends(get_db)):
    return render(request, "ops_home.html", {"s": ops_summary(db), "err": err, "ok": ok})


@app.post("/ops/orgs")
def ops_create_org(name: str = Form(...), login: str = Form(...), password: str = Form(...), me: Principal = Depends(OPS),
                   db: Session = Depends(get_db)):
    name, login = name.strip(), login.strip().lower()
    if not name or not LOGIN_RE.match(login):
        return RedirectResponse("/ops?err=로그인 ID 는 영문 소문자·숫자·하이픈 3~31자", status_code=303)
    if len(password) < 8:
        return RedirectResponse("/ops?err=비밀번호는 8자 이상", status_code=303)
    if db.scalar(select(Org).where((Org.login == login) | (Org.name == name))):
        return RedirectResponse("/ops?err=이미 있는 고객사 이름 또는 로그인 ID", status_code=303)
    db.add(Org(name=name, login=login, password_hash=hash_password(password)))
    db.commit()
    return RedirectResponse(f"/ops?ok=고객사 {name} 계정을 만들었습니다", status_code=303)


@app.post("/ops/jobs/{job_id}/retry")
def ops_retry_job(job_id: str, bg: BackgroundTasks, me: Principal = Depends(OPS), db: Session = Depends(get_db)):
    j = db.get(Job, job_id)
    if not j:
        raise HTTPException(404)
    if j.status != "FAILED" or config.PROCESSOR_MODE != "inline" or not store().exists(j.upload_key):
        return RedirectResponse("/ops?err=재처리할 수 없는 작업 (실패 상태·inline 모드·업로드 원본 필요)", status_code=303)
    j.status, j.error = "UPLOADED", None
    db.commit()
    bg.add_task(run_inline, j.id, j.upload_key)
    return RedirectResponse(f"/ops?ok=작업 {j.id} 재처리를 시작했습니다", status_code=303)


@app.get("/healthz")
def healthz(db: Session = Depends(get_db)):
    db.execute(select(1))
    return {"ok": True, "storage": config.STORAGE_MODE, "processor": config.PROCESSOR_MODE}
