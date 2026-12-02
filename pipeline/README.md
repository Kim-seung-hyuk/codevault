# 솔트 난독화 + 블록체인형 원장 파이프라인 (멘토링 반영, 실험 브랜치)

멘토 제안: **솔트로 난독화하고, 난독화한 결과는 블록체인으로 서버에 안전하게 남기고, 워터마크는 유지한다.**
입력은 검사관이 먼저 보고, 로드밸런서를 거쳐 워커가 처리한다. 1만·10만·100만 줄 규모별 시간과 CPU·GPU 비교표를 낸다.

```
업로드 ─▶ 검사관(inspector) ─▶ 로드밸런서(balancer) ─▶ 워커 × N ─────────────▶ 원장(ledger) 블록
          경로·작업량 판정        큰 작업부터, 빈 워커에게   ① 솔트 난독화            해시·머클 뿌리·서명
          full / generic / reject                           ② 지문 삽입 (8층 / 범용)   └▶ 결과물 저장소 (S3)
                                                            ③ 지문 다시 읽어 검증       └▶ 솔트 금고 (Secrets Manager)
                                                            ④ SHA-256
```

## 1. 솔트 난독화 — `obfuscate.js`

- 함수 안 지역 이름(파라미터·지역 변수·안쪽 함수·catch 변수)을 `_` + HMAC-SHA256(솔트, 원래이름) 앞 12자리로 바꾼다. 주석과 원래 줄 모양도 없어진다.
- 솔트는 **(작업, 협력사)마다 새로 뽑는 16바이트 난수**다. 솔트가 같으면 결과도 같아 다시 만들 수 있고, 솔트가 다르면 지역 이름이 모두 달라진다.
- 최상위 이름(`GAME_CONFIG`, `PALETTE`, 데이터 표, 공개 함수), 객체 키, 리터럴 값, 문장 순서는 **일부러 그대로 둔다**. 지문 L2~L5·L8이 그 자리를 읽기 때문이다.
- 순서는 **난독화 다음에 지문**이다. 지문이 마지막에 들어가니 L1(zero-width)·L6(줄 끝 공백)도 그대로 살아남는다.
- 스코프를 분석해서 이름을 바꾼다. 같은 이름이 가려지는 경우(shadowing)와 전역 참조도 보존되는지 `tests/pipeline.js`로 확인한다. 블록 스코프(`let`/`const`)는 함수 스코프로 근사한다. 이름에서 새 이름으로 가는 매핑이 단사라서 의미는 유지된다.

## 2. 지문 유지 — `process-file.js`

| 경로 | 대상 | 들어가는 층 | 판정 |
|---|---|---|---|
| full | 게임형 파일(GAME_CONFIG·PALETTE·함수 10~12개) | 기존 8층: L1~L6 + L7 화면 + L8 데이터 표 | 기존 `extract` |
| generic | 그 밖의 JS | L1 zero-width, L5 소수 상수, L6 줄 끝 공백 | 같은 `extract`(L1·L5·L6 합의) |

검사관이 full로 판정했더라도 워커의 정밀 검증(`analyze`)을 통과하지 못하면 generic으로 내려서 처리한다.
결과물은 하나도 빠짐없이 **곧바로 `extract`로 다시 읽어 같은 협력사가 나오는지 확인**한다. 이 확인을 통과하지 못하면 `failed`로 보고한다.

## 3. 블록체인형 원장 — `ledger.js`

- 블록 = `{index, time, prevHash, merkleRoot, count, records[], hash, sig}`. 블록마다 앞 블록의 해시를 품어서 체인이 된다.
- `sig`는 서버 Ed25519 키로 한 서명이다. 키가 없으면 블록을 다시 계산해 끼워 넣어도 검증에서 걸린다(테스트에 있음).
- 머클 뿌리를 두었기 때문에 블록 전체 없이도 "이 결과물이 원장에 있다"를 증명할 수 있다(`findByOutHash` → `verifyProof`).
- **원장에 넣는 것**: 원본·결과물 해시, 이름표(역매핑) 해시, 솔트 커밋 = SHA-256(솔트‖작업‖협력사).
- **원장에 넣지 않는 것**: 소스 코드, 솔트 원문. 결과물은 S3에, 솔트는 비밀 금고(Secrets Manager/KMS)에 둔다.
  원장이 새어 나가도 코드와 솔트는 드러나지 않는다. 결과물이나 솔트를 누가 몰래 바꾸면 해시가 맞지 않아 드러난다.
- 공개 블록체인을 쓰지 않은 이유: 운영자가 하나뿐인 서비스라 채굴·합의 비용을 낼 이유가 없다. 필요한 성질은 "변조를 알아챌 수 있다"는 것 하나이고, 해시 체인 + 서명 + 머클로 충분하다.
  외부에서도 믿게 하려면 블록 head 해시를 주기적으로 S3 Object Lock(WORM) 버킷이나 공개 체인에 앵커링하면 된다(아직 구현하지 않음).
  참고로 Amazon QLDB는 2025-07-31에 서비스가 종료되어 후보에서 뺐다. Amazon Managed Blockchain(Hyperledger Fabric)은 이번 규모에 비해 과하다.

## 4. 검사관과 로드밸런서

- 검사관(`inspector.js`)은 한 스레드로 모든 파일을 보기 때문에 **AST 파싱은 하지 않고 바이트만 훑는다**. 판정 내용은 다음과 같다.
  - JS인지, 크기가 8MB를 넘는지, 바이너리 문자가 있는지
  - **이미 지문이 들어 있는지**(이중 삽입 방지)
  - 게임형인지, minify된 코드인지
  - 작업량 cost = 바이트 × 경로별 가중치
- 로드밸런서(`balancer.js`)는 두 전략을 지원한다. `least-loaded`는 큰 작업부터 손이 빈 워커에게 주고, `round-robin`은 미리 고정해서 배정한다. 워커는 별도 프로세스(`child_process.fork`)로 띄운다.
- AWS로 옮길 때의 대응: 검사관 = API(또는 Lambda), 큐 = SQS, 워커 = EC2 Auto Scaling 그룹(또는 AWS Batch/Fargate), 원장 = EC2의 PostgreSQL 또는 파일 + S3 Object Lock 앵커.

## 실행

```powershell
node pipeline/run.js games --marks 3,7 --workers 4 --data data/demo
```
```powershell
node pipeline/run.js --verify-ledger --data data/demo
```
```powershell
node tests/pipeline.js
```
```powershell
node bench/bench.js --sizes 10000,100000,1000000 --workers 1,2,4,8,12,16
```
```powershell
node bench/cost-model.js bench/results.json
```

벤치마크 결과와 CPU·GPU 비교는 [`bench/RESULTS-bench.md`](../bench/RESULTS-bench.md)에 정리한다.
