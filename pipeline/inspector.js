// inspector.js — 검사관: 업로드된 소스를 "가볍게" 훑어 경로(route)와 작업량(cost)을 정한다.
//
// 검사관은 파이프라인 맨 앞에서 한 스레드로 모든 파일을 보므로, 무거운 AST 파싱은 하지 않는다(O(바이트) 스캔만).
// 정밀 검증(analyze)은 워커가 하고, 실패하면 워커가 full → generic 으로 내려 처리한다.
//
//   route   조건                                              워커가 하는 일
//   full    GAME_CONFIG·PALETTE 가 있는 게임형 파일              난독화 → 8층 지문(L1~L6, L7 화면, L8 데이터) → 검증
//   generic 그 밖의 JS                                         난독화 → 범용 지문(L1 zero-width, L5 소수, L6 줄끝공백) → 검증
//   reject  JS 가 아님·이미 지문이 있음·너무 큼                   처리하지 않고 사유를 남김
const { _internal: { ZW0, ZW1 } } = require("../lambda/lib/watermark");

const MAX_FILE_BYTES = 8 * 1024 * 1024;
const ZW_RUN = new RegExp(`[${ZW0}${ZW1}]{16}`);
// 워커 실측 단가 비율(바이트당): full 이 generic 보다 L8·L7·검증 때문에 무겁다 (bench 결과로 보정)
const COST_WEIGHT = { full: 1.6, generic: 1.0 };

function inspect(name, code) {
  const bytes = Buffer.byteLength(code);
  let lines = 1;
  for (let i = code.indexOf("\n"); i !== -1; i = code.indexOf("\n", i + 1)) lines++;
  const reasons = [];
  let route = "generic";
  if (!/\.(c|m)?js$/i.test(name)) { route = "reject"; reasons.push("JS 파일이 아님"); }
  else if (bytes > MAX_FILE_BYTES) { route = "reject"; reasons.push(`파일이 너무 큼 (${bytes}B > ${MAX_FILE_BYTES}B) — 나눠서 올릴 것`); }
  else if (code.indexOf("\u0000") !== -1) { route = "reject"; reasons.push("바이너리 문자 포함"); }
  else if (ZW_RUN.test(code)) { route = "reject"; reasons.push("이미 CodeVault 지문(zero-width)이 있음 — 이중 삽입 방지"); }
  else if (/\bvar\s+GAME_CONFIG\s*=\s*\{/.test(code) && /\bvar\s+PALETTE\s*=\s*\[/.test(code)) route = "full";
  if (route !== "reject" && bytes / lines > 300) reasons.push("한 줄 평균이 300자 이상 — 이미 minify 된 코드로 보임 (L6 약함)");
  return { name, bytes, lines, route, reasons, cost: route === "reject" ? 0 : Math.round(bytes * COST_WEIGHT[route]) };
}

/** 여러 파일을 검사해 요약까지 낸다 */
function inspectAll(files) {
  const t0 = process.hrtime.bigint();
  const items = files.map((f) => inspect(f.name, f.code));
  const ms = Number(process.hrtime.bigint() - t0) / 1e6;
  const sum = (route, k) => items.filter((i) => !route || i.route === route).reduce((s, i) => s + i[k], 0);
  return {
    items, ms,
    summary: {
      files: items.length, lines: sum(null, "lines"), bytes: sum(null, "bytes"),
      full: items.filter((i) => i.route === "full").length,
      generic: items.filter((i) => i.route === "generic").length,
      reject: items.filter((i) => i.route === "reject").length,
    },
  };
}

module.exports = { inspect, inspectAll, COST_WEIGHT };
