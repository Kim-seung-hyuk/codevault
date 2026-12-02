// balancer.js — 로드밸런서: 검사관이 매긴 cost 를 보고 워커 풀에 파일을 나눠 준다.
//
//   strategy        방식                                                         특징
//   least-loaded    큰 작업부터(LPT) 줄 세우고, 손이 빈 워커에게 바로 다음 작업      파일 크기가 들쭉날쭉해도 끝나는 시점이 고르다
//   round-robin     파일 순서대로 워커 0,1,2… 에 미리 고정 배정                      구현은 단순하지만 큰 파일이 몰리면 한 워커만 늦게 끝남
//
// AWS 로 옮기면: 검사관 = API/Lambda, 큐 = SQS, 워커 = EC2 Auto Scaling 그룹(또는 Fargate/Batch).
//   여기서는 한 머신에서 워커를 "프로세스"(child_process.fork)로 띄워 같은 구조를 흉내 내고 처리량을 잰다.
//   (worker_threads 를 쓰지 않는 이유: 이 개발 PC 에서 한 프로세스 안의 스레드들은 코어 1개 몫으로 묶여
//    병렬이 되지 않았다 — 순수 정수 루프로 확인. 프로세스는 8개까지 선형 확장. bench/RESULTS-bench.md 참고)
const path = require("path");
const os = require("os");
const { fork } = require("child_process");

class Balancer {
  constructor(size = os.cpus().length, workerData = {}) {
    this.size = size;
    this.workers = Array.from({ length: size }, () => {
      const w = fork(path.join(__dirname, "worker.js"), [], { serialization: "advanced", stdio: ["ignore", "inherit", "inherit", "ipc"] });
      w.send({ init: workerData });
      return w;
    });
  }

  /**
   * @param {{task:object, cost:number}[]} jobs
   * @returns {Promise<{results:object[], errors:object[], perWorker:{tasks:number,cost:number,busyMs:number}[], wallMs:number}>}
   */
  run(jobs, { strategy = "least-loaded", onProgress } = {}) {
    const n = this.size;
    const perWorker = Array.from({ length: n }, () => ({ tasks: 0, cost: 0, busyMs: 0 }));
    const results = new Array(jobs.length), errors = [];
    let queues;
    if (strategy === "round-robin") {
      queues = Array.from({ length: n }, () => []);
      jobs.forEach((j, i) => queues[i % n].push(i));
    } else if (strategy === "least-loaded") {
      const order = jobs.map((_, i) => i).sort((a, b) => jobs[b].cost - jobs[a].cost);
      queues = null; this._shared = order;
    } else throw new Error("알 수 없는 strategy: " + strategy);

    const t0 = Date.now();
    let done = 0;
    return new Promise((resolve, reject) => {
      if (!jobs.length) return resolve({ results: [], errors, perWorker, wallMs: 0 });
      const next = (w) => (queues ? queues[w].shift() : this._shared.shift());
      const dispatch = (w) => {
        const i = next(w);
        if (i === undefined) return;
        perWorker[w].tasks++; perWorker[w].cost += jobs[i].cost;
        this.workers[w].send({ id: i, task: jobs[i].task });
      };
      this.workers.forEach((worker, w) => {
        worker.removeAllListeners("message"); worker.removeAllListeners("error"); worker.removeAllListeners("exit");
        worker.on("message", (m) => {
          perWorker[w].busyMs += m.busyMs;
          if (m.ok) results[m.id] = m.result; else errors.push({ name: jobs[m.id].task.name, error: m.error });
          done++;
          if (onProgress) onProgress(done, jobs.length);
          if (done === jobs.length) resolve({ results, errors, perWorker, wallMs: Date.now() - t0 });
          else dispatch(w);
        });
        worker.on("error", reject);
        worker.on("exit", (code) => { if (done < jobs.length && code) reject(new Error(`워커 ${w} 종료 (code ${code})`)); });
        dispatch(w);
      });
    });
  }

  async close() {
    await Promise.all(this.workers.map((w) => new Promise((res) => { if (w.exitCode !== null) return res(); w.removeAllListeners("exit"); w.once("exit", res); w.kill(); })));
  }
}

module.exports = { Balancer };
