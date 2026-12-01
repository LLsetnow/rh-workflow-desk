const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

function createMockCard(nodeId, inputId, inputIds, rect) {
  const classes = new Set(["input-card", "node-accordion-card"]);
  let currentRect = { ...rect };
  const attrs = { "aria-expanded": "false" };
  const animCalls = [];
  const trigger = {
    setAttribute(name, value) { attrs[name] = String(value); },
    getAttribute(name) { return attrs[name]; },
  };
  return {
    dataset: { nodeId, inputId, inputIds: inputIds.join(",") },
    offsetWidth: 400,
    classList: {
      add(...names) { names.forEach((n) => classes.add(n)); },
      remove(...names) { names.forEach((n) => classes.delete(n)); },
      toggle(name, force) {
        const next = force === undefined ? !classes.has(name) : Boolean(force);
        if (next) classes.add(name);
        else classes.delete(name);
        if (name === "is-expanded") {
          currentRect = next ? { left: 0, top: 60, bottom: 260, height: 200 } : { ...rect };
        }
        return next;
      },
      contains(name) { return classes.has(name); },
    },
    querySelector(selector) {
      return selector === ".node-tile-trigger" ? trigger : null;
    },
    getBoundingClientRect() { return { ...currentRect }; },
    animate(keyframes, options) {
      animCalls.push({ keyframes, options });
      return { cancel() {}, onfinish: null, oncancel: null };
    },
    _trigger: trigger,
    _animCalls: animCalls,
  };
}

function loadAccordionRuntime(cards) {
  const source = fs.readFileSync(path.join(__dirname, "../static/app.js"), "utf8");
  const startup = source.indexOf("  bindEvents();");
  assert.notEqual(startup, -1);
  const grid = {
    querySelectorAll(selector) {
      return selector === ".node-accordion-card" ? cards : [];
    },
  };
  const document = {
    documentElement: { scrollHeight: 1600, clientHeight: 800 },
    querySelector(selector) {
      if (selector === ".workflow-node-grid") return grid;
      return null;
    },
    querySelectorAll(selector) {
      if (selector === ".input-card[data-input-id]") return cards;
      return [];
    },
  };
  const window = {
    innerHeight: 800,
    scrollY: 0,
    matchMedia() { return { matches: false }; },
    scrollTo() {},
    setTimeout() { return 1; },
    clearTimeout() {},
  };
  const context = vm.createContext({ document, window, Map });
  vm.runInContext(
    source.slice(0, startup) + "  globalThis.api = { effectiveWorkflowAnalysis, toggleNodeAccordion, jumpToInput, appState };\n})();",
    context
  );
  return context.api;
}

test("effectiveWorkflowAnalysis merges legacy same-node items and expands all node scalar params", () => {
  const api = loadAccordionRuntime([]);
  const workflow = {
    "79": {
      class_type: "MiniMaxH3DualClockSamplerT8",
      _meta: { title: "采样器" },
      inputs: { steps: 20, shift_video: 5, sampler_name: "euler", model: ["1", 0] },
    },
    "96": {
      class_type: "LoadImage",
      _meta: { title: "人物参考图" },
      inputs: { image: "face.png" },
    },
  };
  const legacyConfig = {
    mode: "manual",
    items: [
      { id: "79:steps", node_id: "79", field: "steps", label: "步数", kind: "number", required: true },
      { id: "96:image", node_id: "96", field: "image", label: "人物参考图 · image", kind: "file", required: true },
      { id: "79:shift_video", node_id: "79", field: "shift_video", label: "视频偏移", kind: "number", required: false },
    ],
  };

  const result = api.effectiveWorkflowAnalysis({}, legacyConfig, workflow);
  assert.deepEqual(Array.from(result.input_nodes, (n) => n.node_id), ["79", "96"]);
  assert.equal(result.input_nodes[0].label, "采样器");
  assert.equal(result.input_nodes[1].label, "人物参考图");
  assert.deepEqual(Array.from(result.custom_inputs, (i) => i.id), ["79:steps", "79:shift_video", "79:sampler_name"]);
  assert.deepEqual(Array.from(result.file_inputs, (i) => i.id), ["96:image"]);
  assert.equal(result.custom_inputs[0].required, true);
  assert.equal(result.custom_inputs[2].required, false);
});

test("toggleNodeAccordion enforces single-open accordion and animates reflowed cards", () => {
  const cardA = createMockCard("10", "10:image", ["10:image"], { left: 0, top: 0, bottom: 44, height: 44 });
  const cardB = createMockCard("79", "79:steps", ["79:steps", "79:cfg"], { left: 180, top: 0, bottom: 44, height: 44 });
  const api = loadAccordionRuntime([cardA, cardB]);

  api.toggleNodeAccordion("79");
  assert.equal(api.appState.expandedNodeId, "79");
  assert.equal(cardA.classList.contains("is-expanded"), false);
  assert.equal(cardB.classList.contains("is-expanded"), true);
  assert.equal(cardB._trigger.getAttribute("aria-expanded"), "true");
  assert.ok(cardB._animCalls.length >= 1, "expected FLIP animation on moved card");

  api.toggleNodeAccordion("10");
  assert.equal(api.appState.expandedNodeId, "10");
  assert.equal(cardA.classList.contains("is-expanded"), true);
  assert.equal(cardB.classList.contains("is-expanded"), false);
  assert.equal(cardB._trigger.getAttribute("aria-expanded"), "false");

  api.toggleNodeAccordion("10");
  assert.equal(api.appState.expandedNodeId, "");
  assert.equal(cardA.classList.contains("is-expanded"), false);
});

test("jumpToInput expands the card matching a secondary sub-parameter input id", () => {
  const cardA = createMockCard("10", "10:image", ["10:image"], { left: 0, top: 0, bottom: 44, height: 44 });
  const cardB = createMockCard("79", "79:steps", ["79:steps", "79:cfg"], { left: 180, top: 0, bottom: 44, height: 44 });
  const api = loadAccordionRuntime([cardA, cardB]);

  api.jumpToInput("79:cfg");
  assert.equal(api.appState.expandedNodeId, "79");
  assert.equal(cardB.classList.contains("is-expanded"), true);
  assert.equal(cardB.classList.contains("input-target"), true);
});
