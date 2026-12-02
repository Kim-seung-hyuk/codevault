// ledger.js — 블록체인형 원장: 난독화·지문 결과를 "고칠 수 없게" 서버에 남긴다.
//
// 구조 (허가형 단일 운영자 체인 — 공개 블록체인처럼 채굴·합의는 없다)
//   블록 = { index, time, prevHash, merkleRoot, count, records[], hash, sig }
//   record = { jobId, file, markId, route, srcHash, outHash, mapHash, saltCommit, lines, bytes }
//   hash   = SHA-256(index|time|prevHash|merkleRoot|count)   ← 앞 블록 hash 를 품어서 체인이 된다
//   sig    = Ed25519(서버 비밀키, hash)                        ← 서버만 블록을 만들 수 있음
//   merkleRoot = 레코드 해시들의 머클 트리 뿌리 → 파일 하나가 원장에 있음을 블록 전체 없이 증명(머클 증명)
//
// 원장에 무엇을 넣고 무엇을 안 넣나
//   넣음: 원본·결과물의 해시, 이름표(역매핑) 해시, 솔트 커밋 = SHA-256(salt‖jobId‖markId)
//   안 넣음: 소스 코드 자체, 솔트 원문 → 결과물은 객체 저장소(S3), 솔트는 비밀 금고(Secrets Manager/KMS)에.
//   그래서 원장이 새어도 코드·솔트는 드러나지 않고, 누가 결과물·솔트를 몰래 바꾸면 해시가 맞지 않아 드러난다.
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");

const sha256 = (s) => crypto.createHash("sha256").update(s).digest("hex");
const GENESIS = "0".repeat(64);

function recordHash(r) {
  return sha256([r.jobId, r.file, r.markId, r.route, r.srcHash, r.outHash, r.mapHash, r.saltCommit, r.lines, r.bytes].join("|"));
}
function merkleLevels(leaves) {
  if (!leaves.length) return [[sha256("")]];
  const levels = [leaves.slice()];
  while (levels[levels.length - 1].length > 1) {
    const cur = levels[levels.length - 1], up = [];
    for (let i = 0; i < cur.length; i += 2) up.push(sha256(cur[i] + (cur[i + 1] ?? cur[i])));
    levels.push(up);
  }
  return levels;
}
const merkleRoot = (leaves) => { const l = merkleLevels(leaves); return l[l.length - 1][0]; };
function merkleProof(leaves, idx) {
  const levels = merkleLevels(leaves), proof = [];
  for (let d = 0; d < levels.length - 1; d++) {
    const lv = levels[d], sib = idx ^ 1;
    proof.push({ hash: lv[sib] ?? lv[idx], left: sib < idx });
    idx >>= 1;
  }
  return proof;
}
function verifyProof(leaf, proof, root) {
  let h = leaf;
  for (const p of proof) h = p.left ? sha256(p.hash + h) : sha256(h + p.hash);
  return h === root;
}
const headerOf = (b) => [b.index, b.time, b.prevHash, b.merkleRoot, b.count].join("|");

class Ledger {
  /** @param {string} dir 원장 폴더 (chain.jsonl, 서버 키) */
  constructor(dir) {
    this.dir = dir;
    fs.mkdirSync(dir, { recursive: true });
    this.file = path.join(dir, "chain.jsonl");
    const keyFile = path.join(dir, "signing-key.pem");
    if (!fs.existsSync(keyFile)) {
      const { privateKey } = crypto.generateKeyPairSync("ed25519");
      fs.writeFileSync(keyFile, privateKey.export({ type: "pkcs8", format: "pem" }), { mode: 0o600 });
    }
    this.privateKey = crypto.createPrivateKey(fs.readFileSync(keyFile));
    this.publicKey = crypto.createPublicKey(this.privateKey);
    this.blocks = fs.existsSync(this.file)
      ? fs.readFileSync(this.file, "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l)) : [];
  }

  get head() { return this.blocks.length ? this.blocks[this.blocks.length - 1].hash : GENESIS; }

  /** 레코드 묶음을 블록 하나로 붙인다 (blockSize 개씩 쪼개서 여러 블록) */
  append(records, blockSize = 512) {
    const added = [];
    for (let i = 0; i < records.length; i += blockSize) {
      const recs = records.slice(i, i + blockSize);
      const b = { index: this.blocks.length, time: new Date().toISOString(), prevHash: this.head, merkleRoot: merkleRoot(recs.map(recordHash)), count: recs.length, records: recs };
      b.hash = sha256(headerOf(b));
      b.sig = crypto.sign(null, Buffer.from(b.hash, "hex"), this.privateKey).toString("base64");
      this.blocks.push(b);
      fs.appendFileSync(this.file, JSON.stringify(b) + "\n");
      added.push(b);
    }
    return added;
  }

  /** 체인 전체 검증: 링크·블록 해시·머클 뿌리·서명. 처음 깨진 곳을 알려 준다 */
  verify() {
    let prev = GENESIS;
    for (const b of this.blocks) {
      if (b.prevHash !== prev) return { ok: false, at: b.index, why: "prevHash 불일치 (블록이 빠지거나 끼어듦)" };
      if (b.count !== b.records.length || merkleRoot(b.records.map(recordHash)) !== b.merkleRoot) return { ok: false, at: b.index, why: "레코드가 바뀜 (머클 뿌리 불일치)" };
      if (sha256(headerOf(b)) !== b.hash) return { ok: false, at: b.index, why: "블록 헤더가 바뀜" };
      if (!crypto.verify(null, Buffer.from(b.hash, "hex"), this.publicKey, Buffer.from(b.sig, "base64"))) return { ok: false, at: b.index, why: "서명 불일치" };
      prev = b.hash;
    }
    return { ok: true, blocks: this.blocks.length, head: prev };
  }

  /** 결과물 해시로 원장 기록과 머클 증명을 찾는다 (유출본이 우리 빌드인지 확인할 때) */
  findByOutHash(outHash) {
    for (const b of this.blocks) {
      const idx = b.records.findIndex((r) => r.outHash === outHash);
      if (idx >= 0) {
        const leaves = b.records.map(recordHash);
        return { block: b.index, blockHash: b.hash, record: b.records[idx], proof: merkleProof(leaves, idx), merkleRoot: b.merkleRoot };
      }
    }
    return null;
  }
}

const saltCommit = (saltHex, jobId, markId) => sha256(`${saltHex}|${jobId}|${markId}`);

module.exports = { Ledger, recordHash, merkleRoot, merkleProof, verifyProof, saltCommit, sha256 };
