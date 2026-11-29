"""환경변수 설정. EC2 에서는 /etc/codevault.env 를 systemd EnvironmentFile 로 읽는다."""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # 저장소 루트


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


# --- 저장소 / 처리 방식 ---
STORAGE_MODE = _env("STORAGE_MODE", "local")          # local | s3
BUCKET = _env("BUCKET", "")
AWS_REGION = _env("AWS_REGION", _env("AWS_DEFAULT_REGION", "ap-northeast-2"))
LOCAL_STORAGE_DIR = Path(_env("LOCAL_STORAGE_DIR", str(ROOT / "data" / "bucket")))
# lambda : S3 이벤트 → Lambda 가 처리 (실서비스 구성)
# inline : 업로드 완료 통지를 받으면 EC2 가 같은 Lambda 코드를 node 로 직접 실행 (로컬 데모 / IAM 역할이 없을 때 대안)
PROCESSOR_MODE = _env("PROCESSOR_MODE", "inline" if STORAGE_MODE == "local" else "lambda")

# --- DB ---  EC2: postgresql+psycopg2://codevault:<pw>@127.0.0.1:5432/codevault
DATABASE_URL = _env("DATABASE_URL", f"sqlite:///{(ROOT / 'data' / 'codevault.db').as_posix()}")

# --- 비밀값 ---
CALLBACK_SECRET = _env("CALLBACK_SECRET", "dev-callback-secret")   # Lambda ↔ EC2 콜백 서명
WM_SECRET = _env("WM_SECRET", "codevault-demo-secret-v1")          # 워터마크 HMAC 키 (Lambda 와 동일해야 함)
URL_SIGNING_SECRET = _env("URL_SIGNING_SECRET", CALLBACK_SECRET + ":local-url")

# --- 실행 환경 ---
NODE_BIN = _env("NODE_BIN", "node")
LAMBDA_DIR = Path(_env("LAMBDA_DIR", str(ROOT / "lambda")))
SAMPLES_DIR = Path(_env("SAMPLES_DIR", str(ROOT / "games" / "dist")))
PORT = int(_env("PORT", "8000"))
# inline 모드에서 node 프로세스가 콜백할 주소
INTERNAL_BASE_URL = _env("INTERNAL_BASE_URL", f"http://127.0.0.1:{PORT}")
PRESIGN_EXPIRES = int(_env("PRESIGN_EXPIRES", "900"))
ORG_NAME = _env("ORG_NAME", "픽셀웍스 (Pixelworks)")
MAX_UPLOAD_MB = int(_env("MAX_UPLOAD_MB", "20"))

# --- 로그인 (사용자 / 관리자 인터페이스 분리) ---
# 세 역할: 운영자(ops, CodeVault 운영) · 고객사(studio, 게임 업로드·협력사 관리) · 협력사(partner, 자기 빌드만)
LOCAL_DEMO = STORAGE_MODE == "local"
# 세션 쿠키 서명 + 협력사 접근 코드 해시 키. 서버(S3 모드)에서는 콜백 비밀값과 별개로 꼭 넣어야 한다(없으면 시작 거부).
# 바꾸면 모든 세션과 모든 협력사 접근 코드가 무효가 된다(코드 재발급 필요).
SESSION_SECRET = _env("SESSION_SECRET", "local-demo-session-secret" if LOCAL_DEMO else "")
SESSION_HOURS = int(_env("SESSION_HOURS", "12"))
COOKIE_SECURE = _env("COOKIE_SECURE", "0") == "1"          # HTTPS 로 서비스할 때만 1
# 운영자 계정. 로컬 데모에서만 기본값을 쓰고, 서버(S3 모드)에서는 /etc/codevault.env 에 꼭 넣는다.
OPS_USER = _env("OPS_USER", "ops" if LOCAL_DEMO else "")
OPS_PASSWORD = _env("OPS_PASSWORD", "ops-demo" if LOCAL_DEMO else "")
# 처음 실행할 때 만드는 기본 고객사 계정 (기존 데이터는 이 고객사로 이전)
DEFAULT_ORG_NAME = _env("DEFAULT_ORG_NAME", ORG_NAME)
DEFAULT_ORG_LOGIN = _env("DEFAULT_ORG_LOGIN", "pixelworks")
DEFAULT_ORG_PASSWORD = _env("DEFAULT_ORG_PASSWORD", "pixelworks-demo" if LOCAL_DEMO else "")
