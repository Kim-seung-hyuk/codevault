# 인수인계 — CodeVault (2026-11-26 기준)

새 세션에서 이어 갈 때 이 파일부터 읽는다. 저장소: https://github.com/Kim-seung-hyuk/codevault (main, 공개)

## 1. 무엇을 만들었나

고객사(인디 스튜디오 "픽셀웍스")가 재배포용 게임을 올리면, 받아 갈 협력사마다 보이지 않는 지문을 넣은 빌드를 돌려주고,
유출본이 나오면 그 파일만으로 어느 협력사 경로인지 역조회하는 서비스. 포지셔닝은 "RE 를 막는 방패가 아니라 지문".
자세한 설명·실측 결과는 `README.md`, `RESULTS*.md`, `evidence/`.

| 영역 | 위치 | 상태 |
|---|---|---|
| 오리지널 게임 3개 | `games/` (comet-shower, lantern-range, moss-hop) | 완료 |
| 지문 엔진 8층 | `lambda/lib/watermark.js`(L1~L6, L8 연결), `semantic.js`(L8), `outputmark.js`(L7 화면) | 완료 |
| Lambda 핸들러 | `lambda/index.js` (S3 uploads/ → outputs/, 실패 failed/, EC2 콜백) | 완료, AWS 미배포 |
| 웹앱 | `webapp/` FastAPI + PostgreSQL(로컬은 SQLite) | 로컬 E2E 통과, AWS 미배포 |
| 배포 자료 | `infra/` 스크립트, `infra/CONSOLE_GUIDE.md`(콘솔 수동 배포) | 작성 완료 |

검증 명령 (전부 통과 상태)
- `npm test` — 게임 요구사항, 스모크, 코드 매트릭스 63건, L8 공격자 측정, 화면(L7) 26건, 블라인드 재구현 재생 테스트. 오지목 0
- `npm run dev` 로 서버를 띄운 뒤 `npm run e2e` — 데모 장면 2~5, 7 재현

## 2. AWS 배포 현황 — 동작 중 (2026-11-26, 역할 분리 배포 2026-11-29)

구성: **S3 저장 + EC2 처리(`STORAGE_MODE=s3`, `PROCESSOR_MODE=inline`)**. Lambda 는 쓰지 않는다(아래 이유).
브라우저 → S3 presigned 업로드 → EC2 가 `lambda/` 코드를 node 로 실행 → S3 `outputs/` → 화면 DONE.
외부 `http://3.93.201.46/healthz` 200. 2026-11-29 역할 분리판 배포 후 공개 주소로 돌린 `tests/e2e_demo.py` ALL PASS (작업당 약 1.7초).
퍼블릭 IP 는 EC2 를 중지·시작할 때마다 바뀐다 (11-26 52.91.90.157 → 11-28 54.224.245.131 → 11-29 54.227.27.85 → 11-29 3.93.201.46).
**수업 계정 관리자가 EC2 를 12시마다 자동으로 중지한다** (사용자 확인, 2026-11-29). 발표 시간이 12시를 걸치지 않게 하고, 켤 때마다 IP 와 S3 CORS 를 확인한다.
2026-11-29 S3 CORS 를 `http://3.93.201.46` 로 바꾼 뒤 Origin 헤더를 붙인 업로드·처리(1.8초)·다운로드·플레이 확인.

| 자원 | 값 |
|---|---|
| 리전 | us-east-1 |
| EC2 | 이름 `codevault`, t3.small, Amazon Linux 2023, 퍼블릭 IP `3.93.201.46`(중지·시작하면 바뀜), 접속 `ec2-user` |
| SSH 키 | `C:\Users\kimse\.ssh\kmuproj-02-key-codevault.pem` (이 PC 에만 있음) |
| 보안 그룹 | SSH 22(내 IP), HTTP 80(0.0.0.0/0) |
| 인스턴스 역할 | `SafeInstanceProfile-kmu-proj-02` → `SafeRole-kmu-proj-02`. 버킷 읽기·쓰기·삭제·presign 확인 |
| S3 | `kmu-proj-02-s3`, 퍼블릭 차단 유지, CORS `http://3.93.201.46` (PUT/GET). 수명 주기 규칙은 아직 없음 |
| 서버 | `/opt/codevault`(main clone), `/etc/codevault.env`, systemd `codevault`, PostgreSQL 로컬 |

계정 제약 (확인된 사실)
- CLI 액세스 키 발급 불가 → 콘솔 작업은 사용자, 서버 작업은 SSH
- `iam:CreatePolicy` 는 `SafePowerUser` 정책이 명시적 거부 → Lambda 실행 역할에 S3 권한을 붙일 수 없어 inline 으로 결정(사용자 결정)
- 인스턴스 역할로는 IAM 조회(ListRoles/GetRole/GetPolicy) 불가

자주 쓰는 명령 (Git Bash)
- 접속: `ssh -i ~/.ssh/kmuproj-02-key-codevault.pem ec2-user@3.93.201.46`
- 코드 반영: 서버에서 `sudo bash /opt/codevault/infra/deploy.sh`
- 로그: `sudo journalctl -u codevault -n 50`
- 원격 E2E: `infra/config.env` 의 계정 값을 `E2E_STUDIO_LOGIN/E2E_STUDIO_PASSWORD/E2E_OPS_USER/E2E_OPS_PASSWORD` 로 넘기고
  `python tests/e2e_demo.py http://3.93.201.46`
  (서버 DB 에 시험용 협력사·작업이 남는다)

로컬에만 있는 것 (git 에 없음): `infra/config.env` (BUCKET=kmu-proj-02-s3, 비밀값)

## 2-1. 화면 세 개 (2026-11-29 역할 분리)

| 화면 | 주소 | 로그인 | 하는 일 |
|---|---|---|---|
| 고객사 콘솔 | `/studio` | 로그인 ID + 비밀번호 | 협력사 등록·접근 코드 발급, 업로드, 작업, 나란히 플레이, 유출본 검사, 공급 중단. 자기 고객사 데이터만 |
| 협력사 포털 | `/partner` | 고객사가 발급한 접근 코드 | 자기 빌드만 목록·다운로드·플레이 |
| 운영자 콘솔 | `/ops` | 운영자 ID + 비밀번호 | 고객사 계정 생성, 전체 작업·실패 재처리, 지문 번호 사용량, 시스템 상태. 협력사 이름·빌드 파일은 못 봄 |

- 서버 계정 비밀번호·세션 비밀값: 이 PC 의 `infra/config.env` (git 제외) 와 서버 `/etc/codevault.env` 에 같은 값
  (`OPS_USER`, `OPS_PASSWORD`, `DEFAULT_ORG_LOGIN`, `DEFAULT_ORG_PASSWORD`, `SESSION_SECRET`). 로컬 데모 기본값은 `admin` / `customer`, 비밀번호 `local-demo` (서버와 다름).
- 2026-11-29 사용자 요청으로 서버 데모 계정을 짧은 값으로 단순화하고, 협력사 3곳에 외우기 쉬운 고정 접근 코드를 넣었다.
  값은 이 PC 의 `infra/config.env` 에만 있다 (`OPS_*`, `DEFAULT_ORG_*`, `DEMO_PARTNER_CODES`). 공개 저장소에는 적지 않는다(자동 안전 검사가 막음)
- 고객사 콘솔에서 협력사 코드를 재발급하면 고정 코드가 무작위 코드로 바뀐다. 서버에서 E2E 를 돌릴 때는
  `E2E_PARTNER_B_CODE` 에 B 의 고정 코드를 넘겨 재발급을 피한다
- 공개 IP 에 짧은 비밀번호라 발표 뒤에는 서버를 끈다
- 접근 코드는 발급 화면에서 한 번만 보인다(서버에는 HMAC 만). 재발급하면 옛 코드와 그 코드로 열린 세션이 바로 끊긴다
- `SESSION_SECRET` 을 바꾸면 모든 세션과 모든 협력사 접근 코드가 무효 → 코드 재발급 필요
- 검사: `python tests/test_roles.py` (역할·고객사 격리·세션 무효화·CSRF·로그인 제한), `npm test` 에 포함
- 배포 전 백업: 서버 `/tmp/codevault-before-roles-202611290225.sql.gz`, `/etc/codevault.env.bak-before-roles`

## 3. 남은 단계

0. EC2 를 다시 켤 때마다(12시 자동 중지) 새 퍼블릭 IP 로 S3 CORS 갱신 — 피하려면 탄력적 IP
1. (선택) S3 수명 주기 규칙 4개 — CONSOLE_GUIDE 2단계
2. 발표 전 IP 고정이 필요하면 탄력적 IP (IP 가 바뀌면 S3 CORS 도 바꿔야 함)
3. 발표 전 DB 정리가 필요하면 요청받아 진행 (E2E 시험 데이터, `E2E 다른 고객사`(e2e-other) 계정이 있음)
4. 발표 후 EC2 중지·정리. 콘솔에서 만들다 만 Lambda `codevault-watermark` 와 그 역할이 있으면 삭제

## 4. 주의

- 비용이 드는 작업(EC2 시작, 탄력적 IP 등)은 실행 전에 사용자에게 확인. 발표 후 EC2 중지·정리(CONSOLE_GUIDE 마지막 절)
- 팀 계정이므로 다른 팀원 리소스를 수정·삭제하지 않는다
- 비밀값·키는 채팅이나 git 에 넣지 않는다
- 한글 경로에서 Node `fs.cpSync` 가 조용히 종료되는 문제가 있었다 — 직접 복사로 우회(`tools/build-lambda-zip.js`)
- 이 세션에서 막혀 진행하지 않은 것: 실제 AI 에게 지문 제거를 시키는 실험, "지우면 시스템이 망가지는 워터마크" 설계.
  다시 요청받으면 진행하지 않는다는 점을 사용자에게 알린다. AI 블라인드 재구현 실험은 사용자가 별도로 수행했다(`evidence/`)
