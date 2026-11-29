"""역할·소유권 검사 테스트 (운영자 / 고객사 / 협력사). 서버 없이 FastAPI TestClient 로 돈다.
    python tests/test_roles.py
검사: 로그인 없이 막히는가, 역할 밖 화면·API 가 막히는가, 다른 고객사·다른 협력사의 데이터가 안 보이는가,
      접근 코드 재발급·공급 중단·쿠키 위조가 제대로 동작하는가, 운영자 화면에 협력사 이름이 새지 않는가.
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="cv-roles-"))
os.environ.update({
    "STORAGE_MODE": "local", "PROCESSOR_MODE": "inline", "LOCAL_STORAGE_DIR": str(TMP / "bucket"),
    "DATABASE_URL": f"sqlite:///{(TMP / 'roles.db').as_posix()}",
    "OPS_USER": "ops", "OPS_PASSWORD": "ops-test-pw", "DEFAULT_ORG_LOGIN": "pixelworks", "DEFAULT_ORG_PASSWORD": "studio-test-pw",
})
sys.path.insert(0, str(ROOT / "webapp"))
sys.stdout.reconfigure(encoding="utf-8")

from fastapi.testclient import TestClient  # noqa: E402

from app import main  # noqa: E402
from app.db import Mark, SessionLocal, utcnow  # noqa: E402

fails = 0


def check(cond, msg):
    global fails
    print(("  PASS " if cond else "  FAIL ") + msg)
    if not cond:
        fails += 1


def client():
    return TestClient(main.app, follow_redirects=False)


def login(c, role, **form):
    r = c.post(f"/login/{role}", data=form)
    return r.status_code == 303 and "err=" not in r.headers.get("location", "")


with client() as anon:
    print("[1] 로그인 없이")
    check(anon.get("/").status_code == 200, "처음 화면(입구 3개)은 공개")
    for path, dest in [("/studio", "/login/studio"), ("/partner", "/login/partner"), ("/ops", "/login/ops"),
                       ("/studio/leak", "/login/studio")]:
        r = anon.get(path)
        check(r.status_code == 303 and r.headers["location"].startswith(dest), f"{path} → {dest}")
    for path in ["/api/jobs", "/api/customers", "/api/partner/builds", "/api/ops/summary"]:
        check(anon.get(path).status_code == 401, f"{path} API 401")
    check(anon.get("/builds/1/download").status_code == 303, "다운로드 → 로그인으로")
    check(anon.get("/healthz").status_code == 200, "/healthz 공개")
    check(not login(anon, "studio", login="pixelworks", password="wrong"), "고객사 비밀번호 틀리면 실패")
    check(not login(anon, "ops", user="ops", password="wrong"), "운영자 비밀번호 틀리면 실패")
    check(not login(anon, "partner", code="AAAAA-BBBBB"), "없는 접근 코드 실패")
    anon.cookies.set("cv_sess", "eyJyIjoib3BzIiwiaSI6MCwiZSI6OTk5OTk5OTk5OX0.deadbeef")
    check(anon.get("/ops").status_code == 303, "위조 쿠키는 로그인 안 된 것으로")
    anon.cookies.clear()
    check(anon.get("/", headers={"Cookie": b"cv_sess=a.\xe9\xff"}).status_code == 200, "깨진 쿠키에도 500 없음")
    check(anon.get("/logout").status_code == 405, "로그아웃은 POST 만 (GET 405)")
    r = anon.post("/login/studio", data={"login": "pixelworks", "password": "studio-test-pw"},
                  headers={"Origin": "http://evil.example"})
    check(r.status_code == 403, "다른 출처에서 온 로그인 POST 차단 (로그인 CSRF)")

studio = client()
print("[2] 고객사 A(픽셀웍스)")
check(login(studio, "studio", login="pixelworks", password="studio-test-pw"), "로그인")
check(studio.get("/studio").status_code == 200, "대시보드")
r = studio.post("/api/customers", json={"name": "퍼블리셔 A", "role": "퍼블리셔"})
pa = r.json(); code_a = pa.get("access_code")
check(r.status_code == 201 and code_a and len(code_a) == 11, f"협력사 등록 + 접근 코드 1회 발급 ({code_a})")
pb = studio.post("/api/customers", json={"name": "현지화 업체 B"}).json()
check("access_code" not in studio.get("/api/customers").text, "목록 API 에는 접근 코드가 없음")
r = studio.post("/api/jobs", json={"customer_ids": [pa["id"], pb["id"]], "filename": "moss-hop.zip"})
job = r.json()
check(r.status_code == 201 and len(job["marks"]) == 2, "작업 생성(빌드 2개)")
mark_a, mark_b = job["marks"][0]["mark_id"], job["marks"][1]["mark_id"]
# 처리 완료를 흉내: 빌드 파일 경로를 채운다 (실제 처리는 E2E 가 검사)
with SessionLocal() as db:
    for mid in (mark_a, mark_b):
        m = db.get(Mark, mid)
        m.zip_key, m.files_prefix, m.size = f"outputs/{job['job_id']}/{mid}/x.zip", f"outputs/{job['job_id']}/{mid}/files/", 1
    m.job.status = "DONE"
    db.commit()
main.store().put(f"outputs/{job['job_id']}/{mark_a}/files/index.html", b"<html>A</html>", "text/html")
check(studio.get(f"/builds/{mark_a}/download").status_code == 302, "자기 빌드 다운로드")
check(studio.get(f"/play/{mark_a}/").status_code == 200, "자기 빌드 플레이")
check(studio.get("/ops").status_code == 403, "운영자 화면 403")
check(studio.get("/api/ops/summary").status_code == 403, "운영자 API 403")
check(studio.get("/partner").status_code == 403, "협력사 포털 403")

ops = client()
print("[3] 운영자")
check(login(ops, "ops", user="ops", password="ops-test-pw"), "로그인")
r = ops.post("/ops/orgs", data={"name": "스튜디오 오로라", "login": "aurora", "password": "aurora-pass-1"})
check(r.status_code == 303 and "ok=" in r.headers["location"], "고객사 계정 생성")
r = ops.post("/ops/orgs", data={"name": "X", "login": "Bad Login!", "password": "12345678"})
check("err=" in r.headers["location"], "잘못된 로그인 ID 거부")
page = ops.get("/ops").text + ops.get("/api/ops/summary").text
check("퍼블리셔 A" not in page and "현지화 업체 B" not in page, "운영자 화면·API 에 협력사 이름이 없음")
check("스튜디오 오로라" in page and "aurora" in page, "고객사 목록은 보임")
check(ops.get(f"/builds/{mark_a}/download").status_code == 403, "운영자는 빌드 다운로드 불가")
check(ops.get("/studio").status_code == 403, "고객사 화면 403")

other = client()
print("[4] 고객사 B(오로라) — 다른 고객사 데이터 격리")
check(login(other, "studio", login="aurora", password="aurora-pass-1"), "로그인")
check(other.get("/api/customers").json() == [], "A 의 협력사가 안 보임")
check(other.get("/api/jobs").json() == [], "A 의 작업이 안 보임")
check(other.get(f"/api/jobs/{job['job_id']}").status_code == 404, "A 의 작업 상세 404")
check(other.get(f"/studio/jobs/{job['job_id']}").status_code == 404, "A 의 작업 화면 404")
check(other.post("/api/jobs", json={"customer_ids": [pa["id"]], "filename": "x.zip"}).status_code == 400, "A 의 협력사로 작업 생성 불가")
check(other.get(f"/builds/{mark_a}/download").status_code == 404, "A 의 빌드 다운로드 404")
check(other.get(f"/play/{mark_a}/").status_code == 404, "A 의 빌드 플레이 404")
check(other.post(f"/studio/builds/{mark_a}/revoke").status_code == 404, "A 의 빌드 공급 중단 404")
check(other.post(f"/api/customers/{pa['id']}/code").status_code == 404, "A 의 협력사 코드 재발급 404")
r = other.post("/api/customers", json={"name": "퍼블리셔 A"})
check(r.status_code == 201, "같은 협력사 이름을 다른 고객사도 쓸 수 있음 (다른 고객사 협력사 이름이 드러나지 않음)")
check(studio.post("/api/customers", json={"name": "퍼블리셔 A"}).status_code == 409, "같은 고객사 안에서는 이름 중복 409")

partner = client()
print("[5] 협력사 A 포털")
check(login(partner, "partner", code=code_a.lower().replace("-", " ")), "접근 코드로 입장 (소문자·공백 허용)")
builds = partner.get("/api/partner/builds").json()
check([b["mark_id"] for b in builds] == [mark_a], "자기 빌드만 보임")
check("현지화 업체 B" not in partner.get("/partner").text, "다른 협력사 이름이 안 보임")
check(partner.get(f"/builds/{mark_a}/download").status_code == 302, "자기 빌드 다운로드")
check(partner.get(f"/builds/{mark_b}/download").status_code == 404, "B 의 빌드 다운로드 404")
check(partner.get(f"/play/{mark_b}/").status_code == 404, "B 의 빌드 플레이 404")
check(partner.get("/studio").status_code == 403 and partner.get("/api/jobs").status_code == 403, "고객사 화면·API 403")
check(partner.post(f"/studio/builds/{mark_a}/revoke").status_code == 403, "공급 중단은 고객사만")
check(partner.get("/samples/moss-hop.zip").status_code == 403, "샘플 원본은 고객사만")

print("[6] 공급 중단 · 코드 재발급")
studio.post(f"/studio/builds/{mark_a}/revoke", data={"back": "/studio"})
check(partner.get(f"/builds/{mark_a}/download").status_code == 410, "공급 중단 후 협력사 다운로드 410")
check(partner.get(f"/play/{mark_a}/").status_code == 410, "공급 중단 후 협력사 플레이 410")
check(partner.get("/api/partner/builds").json()[0]["download_url"] is None, "포털에 다운로드 링크 없음")
new_code = studio.post(f"/api/customers/{pa['id']}/code").json()["access_code"]
check(partner.get("/api/partner/builds").status_code == 401, "재발급하면 옛 코드로 로그인해 있던 세션도 즉시 끊김")
r = partner.get(f"/builds/{mark_b}/download")
check(r.status_code == 303 and r.headers["location"].startswith("/?expired"), "끊긴 세션의 다운로드 링크는 첫 화면으로")
check(not login(client(), "partner", code=code_a), "재발급 후 옛 코드로 입장 불가")
check(login(client(), "partner", code=new_code), "새 코드로 입장")
r = studio.post(f"/studio/builds/{mark_a}/revoke", data={"back": "https://evil.example/"})
check(r.headers["location"] == "/studio", "공급 중단 후 이동 주소는 고객사 콘솔 안으로만")
r = client().post("/login/studio", data={"login": "pixelworks", "password": "studio-test-pw", "next": "//evil.example"})
check(r.headers["location"] == "/studio", "로그인 next 로 외부 이동 불가")

print("[7] 로그인 실패 제한")
brute = client()
last = None
for _ in range(12):
    last = brute.post("/login/partner", data={"code": "ZZZZZ-ZZZZZ"})
check("err=locked" in last.headers["location"], "같은 IP 에서 실패가 쌓이면 잠시 잠김")

print("\n결과:", "ALL PASS" if not fails else f"{fails} FAIL")
sys.exit(1 if fails else 0)
