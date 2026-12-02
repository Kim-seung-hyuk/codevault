// process-file.js — 워커가 파일 하나를 처리하는 순서: 난독화(솔트) → 지문 삽입 → 검증 → 해시
// (워커 스레드 밖에서도 그대로 쓸 수 있게 순수 함수로 둔다 — 테스트·단일 스레드 기준선)
const crypto = require("crypto");
const acorn = require("acorn");
const { generate } = require("astring");
const wm = require("../lambda/lib/watermark");
const { obfuscate } = require("./obfuscate");

const { l5Encode, l5Eligible, l6Embed, ZW0, ZW1, secretOf } = wm._internal;
const sha256 = (s) => crypto.createHash("sha256").update(s).digest("hex");
const now = () => Number(process.hrtime.bigint()) / 1e6;

/** 범용 지문: 게임 구조가 없는 파일에도 들어가는 층만 (L1 zero-width, L5 소수 상수, L6 줄 끝 공백) */
function insertGeneric(code, markId, secretIn) {
  const secret = secretOf({ secret: secretIn });
  const cw = wm.codeword(markId, secret);
  const ast = acorn.parse(code, { ecmaVersion: 2022, sourceType: "script" });
  (function walk(n) {
    if (!n || typeof n !== "object") return;
    if (n.type === "Literal" && l5Eligible(n.value)) { const v = l5Encode(n.value, cw, secret); n.value = v; n.raw = String(v); }
    for (const k in n) { if (k === "loc") continue; const v = n[k]; if (Array.isArray(v)) v.forEach(walk); else if (v && typeof v === "object") walk(v); }
  })(ast);
  let zw = "";
  for (let i = 15; i >= 0; i--) zw += (cw >> i) & 1 ? ZW1 : ZW0;
  return "//" + zw + "\n" + l6Embed(generate(ast), cw);
}

/**
 * @param {{name:string, code:string, route:'full'|'generic', marks:{markId:number, salt:string(hex)}[]}} task
 * @param {{secret?:string, verify?:boolean, keepOutput?:boolean}} opts
 */
function processFile(task, opts = {}) {
  const secret = opts.secret || process.env.WM_SECRET || undefined;
  const verify = opts.verify !== false;
  const t = { obfuscate: 0, watermark: 0, verify: 0, hash: 0 };
  let route = task.route;
  let s = now();
  const srcHash = sha256(task.code);
  t.hash += now() - s;

  let ref = null;
  if (route === "full") {
    s = now();
    const a = wm.analyze(task.code);
    if (!a.ok) route = "generic"; // 검사관이 게임형으로 봤지만 구조 요건 미달 → 범용 경로
    else ref = verify ? wm.semanticReference(task.code) : null;
    t.watermark += now() - s;
  }

  const results = [];
  for (const { markId, salt } of task.marks) {
    s = now();
    const ob = obfuscate(task.code, Buffer.from(salt, "hex"));
    t.obfuscate += now() - s;

    s = now();
    const out = route === "full" ? wm.insert(ob.code, markId, { secret }) : insertGeneric(ob.code, markId, secret);
    t.watermark += now() - s;

    let decision = null, ok = true, layers = [];
    if (verify) {
      s = now();
      const r = wm.extract(out, { secret, references: ref ? [ref] : [] });
      decision = r.decision; layers = r.agreeingLayers;
      ok = r.decision === "IDENTIFIED" && r.markId === markId;
      t.verify += now() - s;
    }

    s = now();
    const outHash = sha256(out);
    const mapHash = sha256(JSON.stringify(ob.map));
    t.hash += now() - s;
    results.push({
      markId, route, srcHash, outHash, mapHash, renamed: ob.renamed, outBytes: Buffer.byteLength(out),
      decision, ok, layers, output: opts.keepOutput ? out : undefined, renameMap: opts.keepOutput ? ob.map : undefined,
    });
  }
  return { name: task.name, route, results, timings: t };
}

module.exports = { processFile, insertGeneric, sha256 };
