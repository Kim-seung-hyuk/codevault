// obfuscate.js — 솔트 기반 난독화 (워터마크 보존형)
//
// 무엇을 바꾸나: 함수 안에서 선언된 지역 이름(파라미터·var/let/const·안쪽 함수·catch 변수)을
//   "_" + HMAC-SHA256(salt, 원래이름) 앞 6바이트(hex) 로 바꾸고, 주석·원래 줄 모양을 없앤다.
// 무엇을 안 바꾸나(워터마크 보존): 최상위 이름(GAME_CONFIG, PALETTE, 데이터 표, 공개 함수), 객체 키,
//   리터럴 값, 최상위 함수의 (파라미터 수, 문장 수), 문장 순서. → L2~L5·L8 이 읽는 자리를 건드리지 않는다.
//   L1·L6 은 난독화 "뒤에" 워터마크를 넣으므로(파이프라인 순서) 영향이 없다.
// 솔트의 의미: 같은 솔트 → 같은 결과(재현 가능), 솔트가 다르면 이름이 전부 달라진다.
//   서버는 솔트를 보관하므로 이름표(역매핑)를 언제든 다시 만들 수 있고, 원장에는 솔트의 커밋(해시)만 남긴다.
const acorn = require("acorn");
const { generate } = require("astring");
const crypto = require("crypto");

const PARSE_OPTS = { ecmaVersion: 2022, sourceType: "script" };
const FN_TYPES = new Set(["FunctionDeclaration", "FunctionExpression", "ArrowFunctionExpression"]);

function saltedName(salt, name) {
  return "_" + crypto.createHmac("sha256", salt).update(name).digest("hex").slice(0, 12);
}

// 패턴(파라미터·선언 대상)에서 묶이는 이름들
function patternNames(p, out) {
  if (!p) return out;
  switch (p.type) {
    case "Identifier": out.push(p.name); break;
    case "AssignmentPattern": patternNames(p.left, out); break;
    case "RestElement": patternNames(p.argument, out); break;
    case "ArrayPattern": p.elements.forEach((e) => patternNames(e, out)); break;
    case "ObjectPattern": p.properties.forEach((q) => patternNames(q.type === "RestElement" ? q : q.value, out)); break;
  }
  return out;
}

// 함수 하나의 스코프에 묶이는 이름 (블록 스코프는 함수 스코프로 근사 — 이름→새이름 매핑이 단사라 의미는 유지된다)
function functionBindings(fn) {
  const names = [];
  fn.params.forEach((p) => patternNames(p, names));
  if (fn.type === "FunctionExpression" && fn.id) names.push(fn.id.name);
  (function scan(n) {
    if (!n || typeof n !== "object") return;
    if (n !== fn.body && FN_TYPES.has(n.type)) {
      if (n.type === "FunctionDeclaration" && n.id) names.push(n.id.name);
      return; // 안쪽 함수의 몸은 그 함수의 스코프
    }
    if (n.type === "VariableDeclaration") n.declarations.forEach((d) => patternNames(d.id, names));
    if (n.type === "ClassDeclaration" && n.id) names.push(n.id.name);
    if (n.type === "CatchClause" && n.param) patternNames(n.param, names);
    for (const k in n) {
      if (k === "loc" || k === "start" || k === "end") continue;
      const v = n[k];
      if (Array.isArray(v)) v.forEach(scan); else if (v && typeof v === "object") scan(v);
    }
  })(fn.body);
  return new Set(names);
}

/**
 * @param {string} code 원본 JS
 * @param {Buffer|string} salt 솔트 (협력사·작업마다 새로 뽑는다)
 * @returns {{ code: string, renamed: number, map: Object<string,string> }}
 */
function obfuscate(code, salt) {
  if (!salt || salt.length < 8) throw new Error("salt 는 8바이트 이상이어야 함");
  const ast = acorn.parse(code, PARSE_OPTS);
  const map = new Map(); // 원래이름 → 새이름
  const nameOf = (n) => { let v = map.get(n); if (!v) { v = saltedName(salt, n); map.set(n, v); } return v; };
  let renamed = 0;

  const isLocal = (name, scopes) => { for (let i = scopes.length - 1; i >= 0; i--) if (scopes[i].has(name)) return true; return false; };

  function visit(node, parent, key, scopes) {
    if (!node || typeof node !== "object") return;
    if (Array.isArray(node)) { node.forEach((c) => visit(c, parent, key, scopes)); return; }
    if (FN_TYPES.has(node.type)) {
      const inner = scopes.concat([functionBindings(node)]);
      // 최상위 함수 선언의 이름은 바깥(최상위) 이름이라 그대로 둔다
      if (node.id && node.type === "FunctionExpression") visit(node.id, node, "id", inner);
      else if (node.id && scopes.length > 0) visit(node.id, node, "id", scopes);
      node.params.forEach((p) => visit(p, node, "params", inner));
      visit(node.body, node, "body", inner);
      return;
    }
    if (node.type === "Identifier") {
      if (scopes.length && isLocal(node.name, scopes)) { node.name = nameOf(node.name); renamed++; }
      return;
    }
    if (node.type === "MemberExpression") {
      visit(node.object, node, "object", scopes);
      if (node.computed) visit(node.property, node, "property", scopes);
      return;
    }
    if (node.type === "Property" || node.type === "MethodDefinition" || node.type === "PropertyDefinition") {
      if (node.shorthand && node.value && node.value.type === "Identifier") {
        // { a } → { a: _xxxx } : 키 이름(공개 모양)은 유지
        const keyName = node.key.name;
        node.value = { ...node.value };
        visit(node.value, node, "value", scopes);
        if (node.value.name !== keyName) { node.shorthand = false; node.key = { type: "Identifier", name: keyName }; }
        return;
      }
      if (node.computed) visit(node.key, node, "key", scopes);
      visit(node.value, node, "value", scopes);
      return;
    }
    if (node.type === "LabeledStatement") { visit(node.body, node, "body", scopes); return; }
    if (node.type === "BreakStatement" || node.type === "ContinueStatement") return;
    for (const k in node) {
      if (k === "loc" || k === "start" || k === "end" || k === "type") continue;
      const v = node[k];
      if (v && typeof v === "object") visit(v, node, k, scopes);
    }
  }
  visit(ast, null, null, []);
  return { code: generate(ast), renamed, map: Object.fromEntries(map) };
}

/** 솔트로 이름표를 다시 만들어 난독화된 이름 → 원래 이름 (원본 이름 목록이 있을 때) */
function reverseMap(salt, originalNames) {
  const r = {};
  for (const n of originalNames) r[saltedName(salt, n)] = n;
  return r;
}

module.exports = { obfuscate, saltedName, reverseMap };
