"""데모 2~5장면(+7장면 한계) 엔드투엔드 재현. 서버가 떠 있어야 한다.
    python tests/e2e_demo.py [http://127.0.0.1:8000]
로그인: 고객사 E2E_STUDIO_LOGIN / E2E_STUDIO_PASSWORD, 운영자 E2E_OPS_USER / E2E_OPS_PASSWORD
(기본값은 로컬 데모 계정 customer / local-demo, admin / local-demo. 서버 계정은 infra/config.env 에서 넘긴다).
협력사 B 접근 코드: E2E_PARTNER_B_CODE 를 주면 그 코드로 입장하고(데모용 고정 코드 유지), 없으면 고객사가 코드를 재발급한다.
협력사 B 는 고객사가 발급한 접근 코드로 협력사 포털에 들어와 자기 빌드를 내려받는다(4장면).
2 업로드 → A/B/C 빌드 생성  3 세 빌드 플레이 파일 확인  4 B 빌드를 terser 로 압축한 유출본  5 유출본 검사 → B 경로
7 강한 난독화본 → 여전히 B (L5), 층을 아는 공격자(scrub) → 표식 없음(오지목 없음)
"""
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

import httpx

sys.stdout.reconfigure(encoding="utf-8")
BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
ROOT = Path(__file__).resolve().parents[1]
c = httpx.Client(base_url=BASE, timeout=60, follow_redirects=True)        # 고객사 콘솔
partner = httpx.Client(base_url=BASE, timeout=60, follow_redirects=True)  # 협력사 B 포털
ok = True


def check(cond, msg):
    global ok
    print(("  PASS " if cond else "  FAIL ") + msg)
    ok &= bool(cond)


print("[0] 고객사 로그인")
r = c.post("/login/studio", data={"login": os.environ.get("E2E_STUDIO_LOGIN", "customer"),
                                  "password": os.environ.get("E2E_STUDIO_PASSWORD", "local-demo")})
check(r.url.path == "/studio", f"고객사 콘솔 진입 ({r.url.path})")
if r.url.path != "/studio":
    sys.exit(1)

print("[1] 협력사 등록 + 접근 코드")
wanted = [("퍼블리셔 A", "퍼블리셔", "NDA-2026-001"), ("현지화 업체 B", "현지화", "NDA-2026-002"), ("스트리머 C", "스트리머", "NDA-2026-003")]
existing = {x["name"]: x for x in c.get("/api/customers").json()}
ids = {}
codes = {}
for name, role, nda in wanted:
    if name not in existing:
        existing[name] = c.post("/api/customers", json={"name": name, "role": role, "nda_ref": nda}).json()
        codes[name] = existing[name]["access_code"]
    elif name == "현지화 업체 B" and os.environ.get("E2E_PARTNER_B_CODE"):
        codes[name] = os.environ["E2E_PARTNER_B_CODE"]  # 데모용 고정 코드를 그대로 쓴다 (재발급하지 않음)
    elif name == "현지화 업체 B":  # 코드는 서버에 해시로만 남아 다시 볼 수 없으니 재발급
        codes[name] = c.post(f"/api/customers/{existing[name]['id']}/code").json()["access_code"]
    else:
        codes[name] = "(재발급 안 함)"
    ids[name] = existing[name]["id"]
check(len(ids) == 3 and all(codes.values()), f"협력사 3곳 {ids}")
r = partner.post("/login/partner", data={"code": codes["현지화 업체 B"]})
check(r.url.path == "/partner", "협력사 B 가 접근 코드로 포털 입장")

for game in ["comet-shower", "lantern-range", "moss-hop"]:
    print(f"\n[2] {game}: presigned 업로드 → 빌드 생성")
    r = c.post("/api/jobs", json={"customer_ids": list(ids.values()), "filename": f"{game}.zip"})
    check(r.status_code == 201, f"작업 생성 {r.status_code}")
    job = r.json()
    zbytes = (ROOT / "games" / "dist" / f"{game}.zip").read_bytes()
    up = job["upload"]
    r = c.request(up["method"], up["url"], content=zbytes, headers=up["headers"])
    check(r.status_code == 200, f"presigned PUT {r.status_code}")
    c.post(f"/api/jobs/{job['job_id']}/uploaded")
    t0 = time.time()
    while time.time() - t0 < 60:
        d = c.get(f"/api/jobs/{job['job_id']}").json()
        if d["status"] in ("DONE", "FAILED"):
            break
        time.sleep(0.5)
    check(d["status"] == "DONE", f"상태 {d['status']} {d.get('error') or ''} ({time.time() - t0:.1f}s)")
    builds = {b["customer"]: b for b in d["builds"]}

    print("[3] 세 빌드 플레이 파일")
    shas = set()
    for name, b in builds.items():
        html = c.get(b["play_url"])
        js = c.get(b["play_url"] + "game.js")
        check(html.status_code == 200 and "game.js" in html.text and js.status_code == 200, f"{name} 플레이 index.html/game.js")
        shas.add(b["sha256"])
    check(len(shas) == 3, "세 빌드 해시가 모두 다름")
    check(c.get(f"/studio/jobs/{job['job_id']}/play").status_code == 200, "나란히 플레이 화면")

    print("[4] B 빌드 다운로드 → terser 유출본")
    b = builds["현지화 업체 B"]
    mine = {x["mark_id"] for x in partner.get("/api/partner/builds").json()}
    check(b["mark_id"] in mine and all(builds[n]["mark_id"] not in mine for n in builds if n != "현지화 업체 B"),
          "협력사 B 포털에는 B 빌드만 보임")
    check(partner.get(builds["퍼블리셔 A"]["download_url"], follow_redirects=False).status_code == 404, "협력사 B 는 A 빌드를 못 받음")
    z = partner.get(b["download_url"])  # 협력사 B 가 포털에서 내려받은 빌드
    check(z.status_code == 200 and zipfile.is_zipfile(io.BytesIO(z.content)), "zip 다운로드")
    with tempfile.TemporaryDirectory() as td:
        zp = Path(td) / "b.zip"
        zp.write_bytes(z.content)
        for attack, expect in [("terser", "TRACED"), ("obfuscate", "TRACED"), ("scrub", "TRACED"), ("datascrub", "NONE")]:
            out = Path(td) / f"leak-{attack}.js"
            subprocess.run(["node", str(ROOT / "tools" / "make-leak.js"), str(zp), attack, "-o", str(out)], check=True, capture_output=True)
            print(f"[5/7] 유출본 검사 ({attack})")
            rep = c.post("/api/leak", files={"file": (out.name, out.read_bytes(), "text/javascript")}).json()
            who = (rep.get("customer") or {}).get("name")
            check(rep["verdict"] == expect and (expect != "TRACED" or who == "현지화 업체 B"),
                  f"{attack}: {rep['headline']} (신뢰도 {rep.get('confidence')}, mark {rep.get('markId')})")
            # HTML 리포트 화면
            page = c.post("/studio/leak", files={"file": (out.name, out.read_bytes(), "text/javascript")})
            check(page.status_code == 200 and rep["headline"] in page.text, "리포트 화면 렌더링")
        print("[5'] 스트리머 화면 스크린샷(PNG) → L7 출력 지문")
        shot = Path(td) / "shot.png"
        subprocess.run(["node", str(ROOT / "tools" / "screenshot.js"), str(zp), "-o", str(shot), "--scale", "2.5"], check=True, capture_output=True)
        rep = c.post("/api/leak", files={"file": ("stream.png", shot.read_bytes(), "image/png")}).json()
        check(rep["verdict"] == "TRACED" and rep["customer"]["name"] == "현지화 업체 B", f"스크린샷: {rep['headline']}")
        page = c.post("/studio/leak", files={"file": ("stream.png", shot.read_bytes(), "image/png")})
        check(page.status_code == 200 and "캔버스별 결과" in page.text, "스크린샷 리포트 화면 렌더링")
        rep = c.post("/api/leak", files={"file": ("b.zip", z.content, "application/zip")}).json()
        check(rep["verdict"] == "TRACED" and rep["exact_build"] == b["mark_id"], "원본 빌드 zip 그대로 → 바이트 일치 + B 경로")

print("\n[8] 다른 고객사 격리 — 운영자가 만든 다른 고객사 계정으로 B 빌드를 검사하면 지목하지 않아야 함")
ops = httpx.Client(base_url=BASE, timeout=60, follow_redirects=True)
r = ops.post("/login/ops", data={"user": os.environ.get("E2E_OPS_USER", "admin"), "password": os.environ.get("E2E_OPS_PASSWORD", "local-demo")})
if r.url.path == "/ops":
    ops.post("/ops/orgs", data={"name": "E2E 다른 고객사", "login": "e2e-other", "password": "e2e-other-pass"})  # 이미 있으면 무시됨
    other = httpx.Client(base_url=BASE, timeout=60, follow_redirects=True)
    r = other.post("/login/studio", data={"login": "e2e-other", "password": "e2e-other-pass"})
    check(r.url.path == "/studio", "다른 고객사 로그인")
    rep = other.post("/api/leak", files={"file": ("b.zip", z.content, "application/zip")}).json()
    check(rep["verdict"] != "TRACED" and "현지화 업체 B" not in json.dumps(rep, ensure_ascii=False),
          f"다른 고객사 계정에서는 B 를 지목하지 않음 ({rep['verdict']})")
    check(other.get(f"/api/jobs/{job['job_id']}").status_code == 404, "다른 고객사는 픽셀웍스 작업을 못 봄")
    summary = ops.get("/api/ops/summary").text
    check("현지화 업체 B" not in summary, "운영자 요약에 협력사 이름이 없음")
else:
    print("  SKIP 운영자 계정 정보 없음 (E2E_OPS_USER / E2E_OPS_PASSWORD)")

print("\n결과:", "ALL PASS" if ok else "FAILURES")
sys.exit(0 if ok else 1)
