// worker.js — 워커 프로세스: 로드밸런서가 보낸 파일을 처리하고 결과·단계별 시간을 돌려준다
//   child_process.fork 로 뜬다 (IPC). 첫 메시지 { init: opts } 로 옵션을 받는다.
const { processFile } = require("./process-file");

let opts = {};
process.on("message", (msg) => {
  if (msg.init) { opts = msg.init; return; }
  const start = Number(process.hrtime.bigint()) / 1e6;
  let reply;
  try {
    reply = { id: msg.id, ok: true, result: processFile(msg.task, opts) };
  } catch (e) {
    reply = { id: msg.id, ok: false, error: String((e && e.message) || e) };
  }
  reply.busyMs = Number(process.hrtime.bigint()) / 1e6 - start;
  process.send(reply);
});
