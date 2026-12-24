// The names a page's scripts use and nothing defines. Run by scripts/page_names.py, which says why; stdin is a list of
// pages, [{page, scripts: [{line, src}]}], stdout a list of findings, [{page, line, name}] or [{page, line, error}].
//   node --expose-internals scripts/page_names.js
// The parser is the acorn node itself carries, so nothing is installed.
"use strict";
const acorn = require("internal/deps/acorn/acorn/dist/acorn");
const ES = new Set(require("vm").runInNewContext("Object.getOwnPropertyNames(globalThis)"));
const BROWSER = new Set(`AbortController AbortSignal Audio AudioContext AudioWorkletNode Blob CSS ClipboardItem CustomEvent DOMException
  DOMMatrix DOMParser DOMPoint DOMRect Element Event EventSource File FileReader FormData Headers HTMLElement Image IntersectionObserver
  KeyboardEvent MediaMetadata MediaStream MouseEvent MutationObserver Node NodeFilter Notification OffscreenCanvas Option
  Path2D PerformanceObserver PointerEvent Request ResizeObserver Response SVGElement TextDecoder TextEncoder TouchEvent URL
  URLSearchParams WebSocket WheelEvent Worker XMLSerializer addEventListener alert atob btoa caches cancelAnimationFrame
  clearInterval clearTimeout confirm console createImageBitmap crypto customElements devicePixelRatio dispatchEvent document
  fetch frames getComputedStyle getSelection history indexedDB innerHeight innerWidth isSecureContext localStorage location
  matchMedia navigator open parent performance postMessage prompt queueMicrotask removeEventListener requestAnimationFrame
  requestIdleCallback screen scrollTo self sessionStorage setInterval setTimeout structuredClone top visualViewport window
`.split(/\s+/));
const FILLED = /^__[A-Z_]+__$/;        // a placeholder the server fills as it serves the page

const isFn = n => /Function/.test(n.type);
function kids(n) {
  const out = [];
  for (const k in n) for (const c of Array.isArray(n[k]) ? n[k] : [n[k]]) if (c && typeof c.type === "string") out.push(c);
  return out;
}
function bound(p, into) {              // the names a pattern binds
  if (!p) return;
  if (p.type === "Identifier") into.add(p.name);
  else if (p.type === "ObjectPattern") p.properties.forEach(q => bound(q.value || q.argument, into));
  else if (p.type === "ArrayPattern") p.elements.forEach(q => bound(q, into));
  else if (p.type === "AssignmentPattern") bound(p.left, into);
  else if (p.type === "RestElement") bound(p.argument, into);
}
function hoisted(n, into) {            // `var`s and functions, up to their function
  if (n.type === "VariableDeclaration" && n.kind === "var") n.declarations.forEach(d => bound(d.id, into));
  if (n.type === "FunctionDeclaration") into.add(n.id.name);
  if (!isFn(n)) kids(n).forEach(c => hoisted(c, into));
}
function lexical(list, into) {         // a block's own `let`, `const` and `class`
  for (const n of list) {
    if (n && n.type === "VariableDeclaration" && n.kind !== "var") n.declarations.forEach(d => bound(d.id, into));
    if (n && n.type === "ClassDeclaration") into.add(n.id.name);
  }
}
function text(n) {                     // a string built from literals alone, or null
  if (n.type === "Literal") return typeof n.value === "string" ? n.value : null;
  if (n.type !== "BinaryExpression" || n.operator !== "+") return null;
  const a = text(n.left), b = a === null ? null : text(n.right);
  return b === null ? null : a + b;
}

function onWindow(n, into) {           // `window.name = ...`, anywhere in the page
  const to = n.type === "AssignmentExpression" && n.left;
  if (to && to.type === "MemberExpression" && !to.computed && to.object.name === "window") into.add(to.property.name);
  kids(n).forEach(c => onWindow(c, into));
}

function check(page, findings) {
  const globals = new Set(page.names || []), trees = [];
  for (const s of page.scripts) {
    try {
      const tree = acorn.parse(s.src, { ecmaVersion: "latest", locations: true });
      hoisted(tree, globals); lexical(tree.body, globals); onWindow(tree, globals);
      trees.push([tree, s.line - 1]);
    } catch (e) { findings.push({ page: page.page, line: s.line - 1 + (e.loc ? e.loc.line : 1), error: e.message }); }
  }
  const visit = (n, scopes, at) => {
    const inner = names => [...scopes, names], all = (list, sc) => list.forEach(c => c && visit(c, sc, at));
    if (n.type === "Identifier") {
      if (!scopes.some(s => s.has(n.name)) && !ES.has(n.name) && !BROWSER.has(n.name) && !FILLED.test(n.name))
        findings.push({ page: page.page, line: at + n.loc.start.line, name: n.name });
    } else if (isFn(n)) {
      const own = new Set(n.type === "ArrowFunctionExpression" ? [] : ["arguments"]);
      if (n.id) own.add(n.id.name);
      n.params.forEach(p => bound(p, own));
      hoisted(n.body, own);
      all([...n.params, n.body], inner(own));
    } else if (n.type === "ClassDeclaration" || n.type === "ClassExpression") {
      all([n.superClass, n.body], inner(new Set(n.id ? [n.id.name] : [])));
    } else if (n.type === "BlockStatement" || n.type === "StaticBlock" || n.type === "SwitchStatement") {
      const own = new Set(), list = n.cases ? n.cases.flatMap(c => c.consequent) : n.body;
      lexical(list, own);
      all(kids(n), inner(own));
    } else if (/^For/.test(n.type)) {
      const own = new Set();
      lexical([n.init, n.left], own);
      all(kids(n), inner(own));
    } else if (n.type === "CatchClause") {
      const own = new Set();
      bound(n.param, own);
      all(kids(n), inner(own));
    } else if (n.type === "MemberExpression") all([n.object, n.computed && n.property], scopes);
    else if (/^(Property|MethodDefinition|PropertyDefinition)$/.test(n.type)) all([n.computed && n.key, n.value], scopes);
    else if (n.type === "LabeledStatement") visit(n.body, scopes, at);
    else if (/^(Break|Continue)Statement$|^MetaProperty$/.test(n.type)) return;
    else if (n.type === "UnaryExpression" && n.operator === "typeof" && n.argument.type === "Identifier") return;
    else {
      const built = n.type === "BinaryExpression" ? text(n) : null;      // a page this script writes, as one string
      const m = built && /<script>([\s\S]*)<\/script>/.exec(built);
      if (m) {
        const found = [];
        check({ page: page.page, scripts: [{ line: 1, src: m[1] }] }, found);
        findings.push(...found.map(f => ({ ...f, line: at + n.loc.start.line })));
      } else all(kids(n), scopes);
    }
  };
  for (const [tree, at] of trees) kids(tree).forEach(c => visit(c, [globals], at));
}

const findings = [];
for (const page of JSON.parse(require("fs").readFileSync(0, "utf8"))) check(page, findings);
console.log(JSON.stringify(findings));
