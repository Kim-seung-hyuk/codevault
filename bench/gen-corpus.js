// gen-corpus.js — 벤치마크용 합성 코드베이스: 목표 줄 수(1만·10만·100만…)만큼 JS 파일을 만든다.
//   구성: 게임형 파일(tools/gen-complex-app.js, GAME_CONFIG·PALETTE·데이터 표 — full 경로) 약 30%
//         + 일반 모듈(지역 변수·클로저·루프·소수 상수·try/catch — generic 경로) 약 70%
//   파일 크기는 150~2500줄로 들쭉날쭉하게(로드밸런서 효과를 보기 위함). 시드가 같으면 같은 코퍼스.
const { generate: genGame } = require("../tools/gen-complex-app");

function makeRng(seed) { let s = seed >>> 0 || 1; return () => ((s = (s * 1664525 + 1013904223) >>> 0) / 4294967296); }

/** 일반 모듈: 함수 F 개 + run(seed) 체크섬 */
function genModule(F, seed) {
  const rnd = makeRng(seed);
  const ri = (a, b) => a + Math.floor(rnd() * (b - a + 1));
  const fl = () => (rnd() * 9 + 0.5).toFixed(ri(2, 5));
  const fns = [];
  for (let i = 0; i < F; i++) {
    const kind = i % 4;
    if (kind === 0) fns.push(`function accumulate${i}(items, factor) {
  var total = 0, count = 0;
  for (var k = 0; k < items.length; k++) {
    var value = items[k] * factor + ${fl()};
    if (value > ${ri(5, 40)}) { total += value * ${fl()}; count++; }
    else { total -= value / ${fl()}; }
  }
  var average = count ? total / count : 0;
  return Math.round(average * 1000) / 1000;
}`);
    else if (kind === 1) fns.push(`function makeCounter${i}(start, step) {
  var current = start;
  var history = [];
  function advance(times) {
    for (var t = 0; t < times; t++) { current = (current + step * ${fl()}) % ${ri(50, 500)}; history.push(current); }
    return current;
  }
  return { advance: advance, size: function () { return history.length; }, last: function () { return history[history.length - 1] || 0; } };
}`);
    else if (kind === 2) fns.push(`function parseRecord${i}(text, fallback) {
  var parts = String(text).split(",");
  var result = { id: 0, score: fallback, tags: [] };
  try {
    result.id = parseInt(parts[0], 10) || ${ri(1, 99)};
    result.score = parseFloat(parts[1]) * ${fl()} || fallback;
    for (var p = 2; p < parts.length; p++) result.tags.push(parts[p].trim().toUpperCase());
  } catch (err) {
    result.tags.push("ERR:" + err.message);
  }
  return result;
}`);
    else fns.push(`function scoreGrid${i}(width, height, seed) {
  var grid = [], best = -1;
  var state = seed >>> 0;
  function next() { state = (state * 1103515245 + 12345) >>> 0; return state / 4294967296; }
  for (var y = 0; y < height; y++) {
    var row = [];
    for (var x = 0; x < width; x++) { var cell = Math.floor(next() * ${ri(10, 99)}) + x * ${fl()}; row.push(cell); if (cell > best) best = cell; }
    grid.push(row);
  }
  return { best: best, rows: grid.length, weight: ${fl()} };
}`);
  }
  const calls = fns.map((_, i) => {
    const kind = i % 4;
    return kind === 0 ? `  sum += accumulate${i}([seed, seed + 1, seed + 2, ${ri(3, 30)}], ${fl()});`
      : kind === 1 ? `  var counter${i} = makeCounter${i}(seed, ${fl()}); sum += counter${i}.advance(${ri(2, 6)}) + counter${i}.size();`
      : kind === 2 ? `  var record${i} = parseRecord${i}(seed + ",${fl()},alpha, beta", ${fl()}); sum += record${i}.id + record${i}.score + record${i}.tags.length;`
      : `  sum += scoreGrid${i}(${ri(2, 5)}, ${ri(2, 5)}, seed).best;`;
  });
  return `// 합성 일반 모듈 (함수 ${F}개) — CodeVault 벤치마크용
"use strict";
${fns.join("\n\n")}

function run(seed) {
  var sum = 0;
${calls.join("\n")}
  return Math.round(sum * 1000) / 1000;
}
if (typeof module !== "undefined") module.exports = { run: run };
`;
}

/** 목표 줄 수만큼 파일 목록 생성 */
function genCorpus(targetLines, seed = 1) {
  const rnd = makeRng(seed * 7 + 3);
  const files = [];
  let lines = 0, idx = 0;
  while (lines < targetLines) {
    const left = targetLines - lines;
    const isGame = rnd() < 0.3;
    let code;
    if (isGame) {
      // 줄 수 ≈ 0.247·N + 140 (F=8 → 최상위 함수 11개, analyze 요건 충족)
      const want = Math.max(150, Math.min(left, 150 + Math.floor(rnd() * 2350)));
      code = genGame(Math.max(40, Math.round((want - 140) / 0.247)), 8, idx + 1);
    } else {
      const want = Math.max(150, Math.min(left, 150 + Math.floor(rnd() * 2350)));
      code = genModule(Math.max(4, Math.round(want / 11.5)), seed * 100003 + idx);
    }
    const n = code.split("\n").length;
    files.push({ name: `${isGame ? "game" : "lib"}/${String(idx).padStart(5, "0")}.js`, code });
    lines += n; idx++;
  }
  return { files, lines, bytes: files.reduce((s, f) => s + Buffer.byteLength(f.code), 0) };
}

module.exports = { genCorpus, genModule };

if (require.main === module) {
  const c = genCorpus(+(process.argv[2] || 10000));
  console.log(`파일 ${c.files.length}개, ${c.lines}줄, ${(c.bytes / 1e6).toFixed(2)}MB, 게임형 ${c.files.filter((f) => f.name.startsWith("game")).length}개`);
}
