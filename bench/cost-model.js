// cost-model.js — 실측(bench/results.json)으로 AWS CPU·GPU 인스턴스별 처리 시간·비용을 추정해 표로 만든다.
//   node bench/cost-model.js [bench/results.json] > bench/COST-TABLE.md
//
// 추정 방법 (가정은 표 아래에 그대로 적는다)
//   1. 워커 1개 처리량 r1 (줄/초) = 이 PC 에서 워커 1개로 100만 줄을 처리한 실측값
//   2. 병렬 효율 e(n) = 실측 처리량(n 워커) / (n · r1)  — n 이 실측 범위를 넘으면 마지막 실측 효율을 그대로 씀
//   3. 인스턴스 처리량 = r1 · vCPU · e(vCPU) · cpuFactor   (cpuFactor: 이 노트북 코어 대비 서버 vCPU 1개 성능 가정)
//   4. GPU 인스턴스: 우리 작업 중 GPU 로 옮길 수 있는 부분 f 만 빨라진다(암달의 법칙).
//      AST 파싱·이름 바꾸기·코드 생성은 분기·포인터 추적이 많은 직렬 작업이라 GPU 에 맞지 않고 CPU 에 남는다.
//      시간 = (1−f)·T_cpu(그 인스턴스의 vCPU) + f·T_cpu/gpuSpeedup + 전송 시간
const fs = require("fs");
const path = require("path");

const file = process.argv[2] || path.join(__dirname, "results.json");
const R = JSON.parse(fs.readFileSync(file, "utf8"));
const LINES = 1_000_000;

// us-east-1 온디맨드 시간당 가격(USD) — 2026-12 웹 검색 확인값과 AWS 공시가. 결제 전 AWS 가격 페이지로 재확인할 것.
const INSTANCES = [
  { name: "c7i.xlarge", kind: "CPU", vcpu: 4, gpu: "-", price: 0.1785 },
  { name: "c7i.4xlarge", kind: "CPU", vcpu: 16, gpu: "-", price: 0.714 },
  { name: "c7i.8xlarge", kind: "CPU", vcpu: 32, gpu: "-", price: 1.428 },
  { name: "c7g.4xlarge (Graviton)", kind: "CPU", vcpu: 16, gpu: "-", price: 0.58 },
  { name: "g4dn.xlarge", kind: "GPU", vcpu: 4, gpu: "T4 ×1", price: 0.526 },
  { name: "g4dn.4xlarge", kind: "GPU", vcpu: 16, gpu: "T4 ×1", price: 1.204 },
  { name: "g6.xlarge", kind: "GPU", vcpu: 4, gpu: "L4 ×1", price: 0.8048 },
  { name: "g5.xlarge", kind: "GPU", vcpu: 4, gpu: "A10G ×1", price: 1.006 },
];
const CPU_FACTOR = 1.0;          // 서버 vCPU 1개 ≈ 이 노트북 코어 1개 (보수적으로 보정 없음 — 실제 EC2 1회 측정으로 갈음할 것)
const GPU_SPEEDUP = 50;          // GPU 로 옮긴 부분은 50배 빨라진다고 가정 (SHA-256·바이트 치환은 GPU 가 잘하는 일)
const PCIE_GBPS = 6;             // 호스트↔GPU 실효 전송 속도 (GB/s), 원본 보내고 결과 받기 = 2회

const big = Math.max(...R.rows.map((r) => r.lines));
const ll = R.rows.filter((r) => r.lines === big && r.strategy === "least-loaded").sort((a, b) => a.workers - b.workers);
const r1row = ll.find((r) => r.workers === 1);
if (!r1row) throw new Error("워커 1개 실측이 없음");
const r1 = r1row.linesPerSec;
const bytesPerLine = r1row.bytes / r1row.lines;
const eff = (n) => {
  const exact = ll.find((r) => r.workers === n);
  if (exact) return exact.linesPerSec / (n * r1);
  const below = ll.filter((r) => r.workers <= n).pop();
  return below.linesPerSec / (below.workers * r1);
};
// 단계별 CPU 비중 (워커 1개 실측)
const st = r1row.stageCpuMs, stTotal = Object.values(st).reduce((a, b) => a + b, 0);
const share = Object.fromEntries(Object.entries(st).map(([k, v]) => [k, v / stTotal]));
// GPU 로 옮길 수 있는 비중: 현실 = 해시만, 낙관 = 해시 + 지문 단계의 절반(L1·L5·L6 의 바이트·수치 처리)
const SCENARIOS = { "현실적(해시만 GPU)": share.hash, "낙관적(해시+지문 절반 GPU)": share.hash + share.watermark * 0.5 };

const fmt = (x, d = 1) => x.toLocaleString("en-US", { maximumFractionDigits: d, minimumFractionDigits: d });
const out = [];
out.push(`# CPU vs GPU — 100만 줄 기준 속도·비용 추정표`);
out.push(``);
out.push(`실측 기반: \`${path.basename(file)}\` (${R.when.slice(0, 10)}, ${R.machine.cpu}, Node ${R.machine.node}).`);
out.push(`워커 1개 처리량 r1 = **${r1.toLocaleString()}줄/초**. 단계별 CPU 비중(워커 1개): ` +
  Object.entries(share).map(([k, v]) => `${k} ${fmt(v * 100)}%`).join(", ") + `.`);
out.push(``);
out.push(`병렬 효율 두 가지: **보수** = 이 노트북 실측 곡선(P코어 4개 + E코어라 8워커를 넘으면 거의 늘지 않음), **서버** = vCPU 수에 선형, 효율 90% 가정.`);
out.push(``);
out.push(`| 인스턴스 | 종류 | vCPU | GPU | 시간당 가격 | 시나리오 | 100만 줄 시간 (보수) | 100만 줄 시간 (서버) | 100만 줄 비용 (보수) | 100만 줄 비용 (서버) |`);
out.push(`|---|---|---:|---|---:|---|---:|---:|---:|---:|`);
const rows = [];
for (const ins of INSTANCES) {
  const scen = ins.kind === "CPU" ? { "CPU 만": 0 } : SCENARIOS;
  for (const [label, f] of Object.entries(scen)) {
    const transfer = ins.kind === "GPU" ? (2 * LINES * bytesPerLine) / (PCIE_GBPS * 1e9) : 0;
    const timeAt = (e) => { const tCpu = LINES / (r1 * ins.vcpu * e * CPU_FACTOR); return (1 - f) * tCpu + (f * tCpu) / GPU_SPEEDUP + transfer; };
    const tA = timeAt(eff(ins.vcpu)), tB = timeAt(0.9);
    const cA = (ins.price / 3600) * tA, cB = (ins.price / 3600) * tB;
    rows.push({ ins, label, t: tB, cost: cB });
    out.push(`| ${ins.name} | ${ins.kind} | ${ins.vcpu} | ${ins.gpu} | $${ins.price.toFixed(4)} | ${label} | ${fmt(tA, 2)}초 | ${fmt(tB, 2)}초 | $${cA.toFixed(5)} | $${cB.toFixed(5)} |`);
  }
}
const best = rows.reduce((a, b) => (a.cost < b.cost ? a : b));
const fastest = rows.reduce((a, b) => (a.t < b.t ? a : b));
out.push(``);
out.push(`- (서버 가정) 가장 싼 선택: **${best.ins.name}** (${best.label}) — 100만 줄당 $${best.cost.toFixed(5)}`);
out.push(`- (서버 가정) 가장 빠른 선택: **${fastest.ins.name}** (${fastest.label}) — 100만 줄 ${fmt(fastest.t, 2)}초`);
out.push(``);
out.push(`가정: 서버 vCPU 1개 성능 = 이 노트북 코어 1개(×${CPU_FACTOR}, Graviton 도 같다고 둠 — 실측 필요), GPU 로 옮긴 부분 ${GPU_SPEEDUP}배, PCIe ${PCIE_GBPS}GB/s, `);
out.push(`인스턴스 기동·과금 최소 단위(초 단위 과금, 최소 60초)는 빼고 순수 처리 시간만 계산. GPU 쪽은 측정이 아니라 모델이다 — 실제 GPU 커널을 만들지 않았다.`);
process.stdout.write(out.join("\n") + "\n");
