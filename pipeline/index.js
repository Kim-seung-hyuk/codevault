// index.js — 전체 흐름: 입력 → 검사관 → 로드밸런서 → 워커(난독화·지문·검증) → 원장(블록) + 결과물 저장
//
//   files ─▶ inspector ─(route, cost)─▶ balancer ─▶ worker × N ─▶ results ─▶ ledger.append (블록)
//                                                                       └─▶ outDir/<mark>/<file> (결과물)
//   솔트는 (작업, 협력사)마다 새로 뽑아 vault 에만 보관하고, 원장에는 솔트 커밋만 남긴다.
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const { inspectAll } = require("./inspector");
const { Balancer } = require("./balancer");
const { Ledger, saltCommit } = require("./ledger");

function phaseTimer() { const t0 = process.hrtime.bigint(); return () => Number(process.hrtime.bigint() - t0) / 1e6; }

/**
 * @param {{name:string, code:string}[]} files
 * @param {object} o
 * @param {number[]} o.marks        협력사 mark_id 목록 (1~255)
 * @param {number} [o.workers]      워커 수
 * @param {Balancer} [o.balancer]   재사용할 풀 (벤치마크용)
 * @param {string} [o.strategy]     least-loaded | round-robin
 * @param {string} [o.dataDir]      원장·금고·결과물 폴더 (없으면 원장을 남기지 않음)
 * @param {boolean} [o.verify]      결과물마다 지문을 다시 읽어 확인 (기본 true)
 * @param {boolean} [o.writeOutputs]
 */
async function runPipeline(files, o) {
  const jobId = o.jobId || "job-" + crypto.randomBytes(6).toString("hex");
  const timings = {};

  // 1) 검사관
  const ins = inspectAll(files);
  timings.inspectMs = ins.ms;
  const accepted = ins.items.map((it, i) => ({ it, code: files[i].code })).filter((x) => x.it.route !== "reject");

  // 2) 솔트 — (작업, 협력사)마다
  const salts = Object.fromEntries(o.marks.map((m) => [m, crypto.randomBytes(16).toString("hex")]));

  // 3) 로드밸런서 → 워커
  const keepOutput = !!o.writeOutputs;
  const balancer = o.balancer || new Balancer(o.workers, { verify: o.verify !== false, keepOutput });
  let stop = phaseTimer();
  const jobs = accepted.map(({ it, code }) => ({
    cost: it.cost, task: { name: it.name, code, route: it.route, marks: o.marks.map((m) => ({ markId: m, salt: salts[m] })) },
  }));
  const run = await balancer.run(jobs, { strategy: o.strategy || "least-loaded", onProgress: o.onProgress });
  timings.processMs = stop();
  if (!o.balancer) await balancer.close();

  // 4) 원장·금고·결과물
  const records = [];
  const stage = { obfuscate: 0, watermark: 0, verify: 0, hash: 0 };
  let verified = 0, failed = [];
  run.results.forEach((r, i) => {
    if (!r) return;
    for (const k in stage) stage[k] += r.timings[k];
    for (const x of r.results) {
      if (x.ok) verified++; else failed.push({ file: r.name, markId: x.markId, decision: x.decision });
      records.push({
        jobId, file: r.name, markId: x.markId, route: x.route, srcHash: x.srcHash, outHash: x.outHash, mapHash: x.mapHash,
        saltCommit: saltCommit(salts[x.markId], jobId, x.markId), lines: accepted[i].it.lines, bytes: x.outBytes,
      });
    }
  });
  stop = phaseTimer();
  let blocks = [];
  if (o.dataDir) {
    const ledger = new Ledger(path.join(o.dataDir, "ledger"));
    blocks = ledger.append(records);
    const vaultDir = path.join(o.dataDir, "vault");
    fs.mkdirSync(vaultDir, { recursive: true });
    fs.appendFileSync(path.join(vaultDir, "salts.jsonl"), o.marks.map((m) => JSON.stringify({ jobId, markId: m, salt: salts[m] })).join("\n") + "\n", { mode: 0o600 });
    if (keepOutput) {
      run.results.forEach((r) => r && r.results.forEach((x) => {
        const p = path.join(o.dataDir, "outputs", jobId, "mark-" + x.markId, r.name);
        fs.mkdirSync(path.dirname(p), { recursive: true });
        fs.writeFileSync(p, x.output);
        fs.writeFileSync(path.join(vaultDir, `${jobId}-mark${x.markId}-${r.name.replace(/[\\/]/g, "_")}.map.json`), JSON.stringify(x.renameMap));
      }));
    }
  }
  timings.ledgerMs = stop();

  return {
    jobId, inspect: ins.summary, rejected: ins.items.filter((i) => i.route === "reject").map((i) => ({ name: i.name, reasons: i.reasons })),
    routes: { full: run.results.filter((r) => r && r.route === "full").length, generic: run.results.filter((r) => r && r.route === "generic").length },
    builds: records.length, verified, failed, errors: run.errors,
    timings, stageCpuMs: stage, perWorker: run.perWorker,
    blocks: blocks.map((b) => ({ index: b.index, hash: b.hash, count: b.count })),
  };
}

module.exports = { runPipeline };
