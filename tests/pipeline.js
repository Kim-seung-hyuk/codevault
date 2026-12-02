// 솔트 난독화 + 워터마크 + 원장 파이프라인 검사
//   node tests/pipeline.js
const fs = require("fs");
const os = require("os");
const path = require("path");
const vm = require("vm");
const assert = require("assert");
const wm = require("../lambda/lib/watermark");
const { obfuscate, reverseMap } = require("../pipeline/obfuscate");
const { inspect } = require("../pipeline/inspector");
const { processFile } = require("../pipeline/process-file");
const { Ledger, recordHash, verifyProof } = require("../pipeline/ledger");
const { runPipeline } = require("../pipeline/index");
const { genModule, genCorpus } = require("../bench/gen-corpus");
const { generate: genGame, battleOutcomes, flipRate } = require("../tools/gen-complex-app");

let pass = 0;
const ok = (name, fn) => { try { fn(); pass++; console.log("  ok  " + name); } catch (e) { console.log("  FAIL " + name + "\n       " + e.message); process.exitCode = 1; } };
const runModule = (c) => { const sb = { Math, String, parseInt, parseFloat, module: { exports: {} } }; vm.createContext(sb); vm.runInContext(c, sb); return sb.module.exports.run(777); };
const SALT_A = Buffer.from("aaaaaaaaaaaaaaaa"), SALT_B = Buffer.from("bbbbbbbbbbbbbbbb");

console.log("[난독화]");
ok("일반 모듈: 난독화해도 결과가 같다", () => { const s = genModule(60, 3); assert.strictEqual(runModule(obfuscate(s, SALT_A).code), runModule(s)); });
ok("게임형 앱: 난독화해도 전투 결과가 같다", () => { const s = genGame(800, 8, 2); assert.strictEqual(flipRate(battleOutcomes(s), battleOutcomes(obfuscate(s, SALT_A).code)), 0); });
ok("같은 솔트 → 같은 결과, 다른 솔트 → 다른 결과", () => {
  const s = genModule(20, 4);
  assert.strictEqual(obfuscate(s, SALT_A).code, obfuscate(s, SALT_A).code);
  assert.notStrictEqual(obfuscate(s, SALT_A).code, obfuscate(s, SALT_B).code);
});
ok("최상위 이름·객체 키는 유지, 지역 이름은 사라짐", () => {
  const s = genModule(8, 5), o = obfuscate(s, SALT_A).code;
  assert(/function accumulate0\(/.test(o) && /advance:/.test(o));
  assert(!/\bvar total\b/.test(o) && !/\bhistory\b/.test(o));
});
ok("솔트로 이름표 역매핑 복원", () => { const o = obfuscate("function f(alpha){var beta=alpha+1;return beta}", SALT_A); const r = reverseMap(SALT_A, ["alpha", "beta"]); assert.deepStrictEqual(Object.keys(o.map).sort(), Object.values(r).sort()); });
ok("가림(shadowing)·전역 참조 보존", () => {
  const s = "var x = 10; function f(a){ var y = a + x; function g(x){ return x * 2 + y; } return g(y) + x; } module.exports = { run: function(){ return f(3); } };";
  const sb = (c) => { const b = { module: { exports: {} } }; vm.createContext(b); vm.runInContext(c, b); return b.module.exports.run(); };
  assert.strictEqual(sb(obfuscate(s, SALT_A).code), sb(s));
});

console.log("[워터마크 유지]");
for (const g of ["comet-shower", "lantern-range", "moss-hop"]) {
  ok(`${g}: 난독화 + 8층 지문 → 같은 협력사로 판정`, () => {
    const src = fs.readFileSync(path.join(__dirname, "..", "games", g, "game.js"), "utf8");
    const r = processFile({ name: g + ".js", code: src, route: "full", marks: [{ markId: 42, salt: SALT_A.toString("hex") }, { markId: 9, salt: SALT_B.toString("hex") }] });
    assert(r.results.every((x) => x.ok), JSON.stringify(r.results.map((x) => [x.markId, x.decision])));
    assert(r.results[0].layers.length >= 6, "층 " + r.results[0].layers);
  });
}
ok("일반 모듈: 범용 지문(L1·L5·L6) 판정", () => {
  const r = processFile({ name: "m.js", code: genModule(40, 9), route: "generic", marks: [{ markId: 77, salt: SALT_A.toString("hex") }] });
  assert(r.results[0].ok, r.results[0].decision);
});
ok("게임형인 척하지만 요건 미달 → generic 으로 내려 처리", () => {
  const code = "var GAME_CONFIG = { a: 1 };\nvar PALETTE = [\"#000000\"];\n" + genModule(30, 1);
  const r = processFile({ name: "x.js", code, route: "full", marks: [{ markId: 5, salt: SALT_A.toString("hex") }] });
  assert.strictEqual(r.route, "generic"); assert(r.results[0].ok);
});
ok("유출 공격(공백·주석 정리)에도 지문 일부 생존", () => {
  const src = fs.readFileSync(path.join(__dirname, "..", "games", "moss-hop", "game.js"), "utf8");
  const out = wm.insert(obfuscate(src, SALT_A).code, 33);
  const stripped = out.split("\n").map((l) => l.trimEnd()).join("\n").replace(/\/\/[^\n]*/g, "");
  const r = wm.extract(stripped, { references: [wm.semanticReference(src)] });
  assert(r.decision === "IDENTIFIED" && r.markId === 33, r.decision);
});

console.log("[검사관]");
ok("경로 분류", () => {
  assert.strictEqual(inspect("a.js", genGame(200, 8, 1)).route, "full");
  assert.strictEqual(inspect("b.js", genModule(5, 1)).route, "generic");
  assert.strictEqual(inspect("c.json", "{}").route, "reject");
  assert.strictEqual(inspect("d.js", wm.insert(genGame(200, 8, 1), 3)).route, "reject");
});

console.log("[원장]");
const dir = fs.mkdtempSync(path.join(os.tmpdir(), "cv-ledger-"));
ok("블록 추가·검증·머클 증명", () => {
  const L = new Ledger(dir);
  const recs = Array.from({ length: 37 }, (_, i) => ({ jobId: "j", file: `f${i}.js`, markId: 1 + (i % 3), route: "generic", srcHash: "s" + i, outHash: "o" + i, mapHash: "m", saltCommit: "c", lines: 10, bytes: 100 }));
  L.append(recs, 16);
  assert.strictEqual(L.verify().ok, true);
  const f = L.findByOutHash("o20");
  assert(f && verifyProof(recordHash(f.record), f.proof, f.merkleRoot));
  assert(!verifyProof(recordHash({ ...f.record, markId: 99 }), f.proof, f.merkleRoot));
});
ok("레코드 변조 감지", () => {
  const L = new Ledger(dir); L.blocks[1].records[3].markId = 200;
  const v = L.verify(); assert(!v.ok && v.at === 1, JSON.stringify(v));
});
ok("블록 삭제 감지", () => { const L = new Ledger(dir); L.blocks.splice(1, 1); assert(!L.verify().ok); });
ok("서명 없이 다시 계산한 블록(키 없음) 감지", () => {
  const L = new Ledger(dir); const crypto = require("crypto");
  const b = L.blocks[2]; b.records[0].markId = 250;
  const { merkleRoot } = require("../pipeline/ledger");
  b.merkleRoot = merkleRoot(b.records.map(recordHash));
  b.hash = crypto.createHash("sha256").update([b.index, b.time, b.prevHash, b.merkleRoot, b.count].join("|")).digest("hex");
  const v = L.verify(); assert(!v.ok && v.why.includes("서명"), JSON.stringify(v));
});

console.log("[전체 파이프라인]");
(async () => {
  const corpus = genCorpus(6000, 11);
  const data = fs.mkdtempSync(path.join(os.tmpdir(), "cv-pipe-"));
  for (const strategy of ["least-loaded", "round-robin"]) {
    const r = await runPipeline(corpus.files, { marks: [4, 8], workers: 3, strategy, dataDir: data });
    ok(`${strategy}: 파일 ${r.inspect.files}개 × 협력사 2 = 빌드 ${r.builds}, 전부 검증`, () => {
      assert.strictEqual(r.builds, corpus.files.length * 2);
      assert.strictEqual(r.verified, r.builds, JSON.stringify(r.failed.slice(0, 3)));
      assert.strictEqual(r.errors.length, 0);
    });
  }
  ok("두 작업 후 원장 체인 정상", () => assert(new Ledger(path.join(data, "ledger")).verify().ok));
  console.log(`\n${pass}개 통과${process.exitCode ? " (실패 있음)" : ""}`);
})();
