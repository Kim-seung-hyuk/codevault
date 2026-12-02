// run.js — 폴더 하나를 파이프라인에 넣는 CLI
//   node pipeline/run.js <소스폴더> --marks 1,2,3 [--workers 8] [--strategy least-loaded|round-robin] [--data data/pipeline] [--no-verify]
//   node pipeline/run.js --verify-ledger [--data data/pipeline]
const fs = require("fs");
const path = require("path");
const os = require("os");
const { runPipeline } = require("./index");
const { Ledger } = require("./ledger");

function arg(name, def) { const i = process.argv.indexOf(name); return i >= 0 ? process.argv[i + 1] : def; }
const dataDir = arg("--data", "data/pipeline");

function listJs(dir, base = dir, out = []) {
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, e.name);
    if (e.isDirectory()) { if (e.name !== "node_modules" && !e.name.startsWith(".")) listJs(p, base, out); }
    else out.push({ name: path.relative(base, p).replace(/\\/g, "/"), code: fs.readFileSync(p, "utf8") });
  }
  return out;
}

(async () => {
  if (process.argv.includes("--verify-ledger")) {
    const v = new Ledger(path.join(dataDir, "ledger")).verify();
    console.log(v.ok ? `원장 정상: 블록 ${v.blocks}개, head ${v.head.slice(0, 16)}…` : `원장 변조 감지: 블록 #${v.at} — ${v.why}`);
    process.exit(v.ok ? 0 : 1);
  }
  const src = process.argv[2];
  if (!src || src.startsWith("--")) { console.error("사용법: node pipeline/run.js <소스폴더> --marks 1,2,3"); process.exit(2); }
  const marks = arg("--marks", "1").split(",").map(Number);
  const files = listJs(src);
  const r = await runPipeline(files, {
    marks, workers: +arg("--workers", Math.max(1, os.cpus().length - 1)), strategy: arg("--strategy", "least-loaded"),
    dataDir, verify: !process.argv.includes("--no-verify"), writeOutputs: true,
  });
  console.log(JSON.stringify({ ...r, perWorker: undefined }, null, 2));
  console.log(`\n결과물: ${path.join(dataDir, "outputs", r.jobId)}  원장: ${path.join(dataDir, "ledger", "chain.jsonl")}`);
})();
