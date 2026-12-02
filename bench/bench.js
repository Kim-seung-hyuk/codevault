// bench.js — 코드 규모(1만·10만·100만 줄) × 워커 수별 처리 시간 측정
//   node bench/bench.js [--sizes 10000,100000,1000000] [--workers 1,2,4,8,16] [--marks 1] [--out bench/results.json]
// 측정 범위: 검사관 → 로드밸런서 → 워커(난독화·지문·검증·해시) → 원장 블록 기록. 코퍼스 생성 시간은 뺀다.
const fs = require("fs");
const os = require("os");
const path = require("path");
const { genCorpus } = require("./gen-corpus");
const { Balancer } = require("../pipeline/balancer");
const { runPipeline } = require("../pipeline/index");

const arg = (n, d) => { const i = process.argv.indexOf(n); return i >= 0 ? process.argv[i + 1] : d; };
const sizes = arg("--sizes", "10000,100000,1000000").split(",").map(Number);
const workerCounts = arg("--workers", "1,2,4,8,16").split(",").map(Number);
const marks = Array.from({ length: +arg("--marks", "1") }, (_, i) => i + 1);
const rrAt = arg("--rr", "8,16").split(",").map(Number); // round-robin 비교를 할 워커 수 (가장 큰 규모에서만)
const out = arg("--out", path.join(__dirname, "results.json"));

(async () => {
  const machine = { cpu: os.cpus()[0].model.trim(), logicalCores: os.cpus().length, memGB: +(os.totalmem() / 2 ** 30).toFixed(1), node: process.version, platform: `${os.platform()} ${os.release()}` };
  console.log("머신:", machine);
  const corpora = {};
  for (const s of sizes) {
    const t = Date.now(); corpora[s] = genCorpus(s, 1);
    console.log(`코퍼스 ${s.toLocaleString()}줄: 파일 ${corpora[s].files.length}개, ${(corpora[s].bytes / 1e6).toFixed(1)}MB (생성 ${Date.now() - t}ms)`);
  }
  const warm = genCorpus(3000, 99);
  const rows = [];
  for (const w of workerCounts) {
    const pool = new Balancer(w, { verify: true });
    await runPipeline(warm.files, { marks, balancer: pool }); // JIT 예열
    const strategies = ["least-loaded"];
    for (const s of sizes) {
      const plan = s === Math.max(...sizes) && rrAt.includes(w) ? strategies.concat("round-robin") : strategies;
      for (const strategy of plan) {
        const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), "cv-bench-"));
        const t0 = process.hrtime.bigint();
        const r = await runPipeline(corpora[s].files, { marks, balancer: pool, strategy, dataDir });
        const wallMs = Number(process.hrtime.bigint() - t0) / 1e6;
        const busy = r.perWorker.map((p) => p.busyMs);
        const mean = busy.reduce((a, b) => a + b, 0) / busy.length;
        const row = {
          lines: corpora[s].lines, files: corpora[s].files.length, bytes: corpora[s].bytes, workers: w, strategy, marks: marks.length,
          wallMs: Math.round(wallMs), linesPerSec: Math.round(corpora[s].lines * marks.length / (wallMs / 1000)),
          inspectMs: +r.timings.inspectMs.toFixed(1), processMs: Math.round(r.timings.processMs), ledgerMs: Math.round(r.timings.ledgerMs),
          stageCpuMs: Object.fromEntries(Object.entries(r.stageCpuMs).map(([k, v]) => [k, Math.round(v)])),
          imbalance: +(Math.max(...busy) / mean).toFixed(3), verified: r.verified, builds: r.builds, failed: r.failed.length,
        };
        rows.push(row);
        console.log(`${String(s).padStart(8)}줄  워커 ${String(w).padStart(2)}  ${strategy.padEnd(12)} ${String(row.wallMs).padStart(7)}ms  ${row.linesPerSec.toLocaleString().padStart(9)}줄/s  불균형 ${row.imbalance}  검증 ${row.verified}/${row.builds}`);
        fs.rmSync(dataDir, { recursive: true, force: true });
      }
    }
    await pool.close();
  }
  fs.writeFileSync(out, JSON.stringify({ when: new Date().toISOString(), machine, marks: marks.length, rows }, null, 2));
  console.log("저장:", out);
})();
