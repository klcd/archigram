// Checkout study page. All data comes from window.ARCHIGRAM_CHECKOUT, which
// examples/build_site_data.py generates from real ArchiGram runs.
(function () {
  const D = window.ARCHIGRAM_CHECKOUT;
  if (!D) return;
  const $ = (id) => document.getElementById(id);
  const esc = (s) =>
    String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  const short = (id) => (id.startsWith("checkout.") ? id.slice("checkout.".length) : id);

  // ---------- Step 1: source viewer ----------
  const FILE_ORDER = [
    "checkout_api.py",
    "auth_guard.py",
    "order_service.py",
    "order_repo.py",
    "postgres_driver.py",
    "retry_helper.py",
    "payment_service.py",
    "stripe_client.py",
    "log_util.py",
    "__init__.py",
  ];
  const sources = [...D.sources].sort(
    (a, b) => FILE_ORDER.indexOf(a.path) - FILE_ORDER.indexOf(b.path)
  );
  const fileTabs = $("file-tabs");
  const codeView = $("code-view");

  function showFile(path, highlight) {
    const src = sources.find((s) => s.path === path);
    if (!src) return;
    fileTabs.querySelectorAll(".seg-btn").forEach((b) => {
      b.setAttribute("aria-selected", String(b.dataset.file === path));
    });
    const [lo, hi] = highlight || [0, -1];
    codeView.innerHTML = src.code
      .replace(/\n$/, "")
      .split("\n")
      .map((line, i) => {
        const n = i + 1;
        const hot = n >= lo && n <= hi ? " hot" : "";
        return `<span class="ln${hot}" data-line="${n}"><i>${n}</i>${esc(line) || " "}</span>`;
      })
      .join("");
    if (highlight) {
      const first = codeView.querySelector(`[data-line="${lo}"]`);
      if (first) codeView.scrollTop = Math.max(0, first.offsetTop - 60);
    }
  }

  sources.forEach((s) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "seg-btn";
    b.setAttribute("role", "tab");
    b.dataset.file = s.path;
    b.textContent = s.path;
    b.addEventListener("click", () => showFile(s.path));
    fileTabs.appendChild(b);
  });
  showFile("order_service.py");

  function jumpTo(file, lines) {
    showFile(file, lines);
    $("code").scrollIntoView({ behavior: "smooth", block: "start" });
  }

  // ---------- Step 2: extraction ----------
  const ir = D.ir;
  const kinds = Object.entries(ir.kinds).map(([k, v]) => `${v} ${k}${v > 1 ? (k.endsWith("s") ? "es" : "s") : ""}`);
  const rels = Object.entries(ir.relations).map(([k, v]) => `${v} ${k}`);
  $("ir-kpis").innerHTML = `
    <div class="kpi"><b>${ir.nodes.length}</b><span>nodes</span><small>${esc(kinds.join(" · "))}</small></div>
    <div class="kpi"><b>${ir.edges.length}</b><span>edges</span><small>${esc(rels.join(" · "))}</small></div>
    <div class="kpi"><b>${esc(D.extractor)}</b><span>extractor</span><small>input sha256 ${esc(D.input_sha256.slice(0, 12))}…</small></div>
  `;
  $("node-count").textContent = `(${ir.nodes.length})`;
  $("edge-count").textContent = `(${ir.edges.length})`;

  const where = (file, a, b) =>
    file
      ? `<button type="button" class="src-link" data-file="${esc(file)}" data-lo="${a}" data-hi="${b ?? a}">${esc(file)}:${a}${b && b !== a ? "–" + b : ""}</button>`
      : "";

  $("node-table").innerHTML =
    "<thead><tr><th>Symbol ID</th><th>Kind</th><th>Source</th></tr></thead><tbody>" +
    ir.nodes
      .map(
        (n) =>
          `<tr><td><code>${esc(n.id)}</code></td><td><span class="kind kind-${esc(n.kind)}">${esc(n.kind)}</span></td><td>${n.lines ? where(n.file, n.lines[0], n.lines[1]) : esc(n.file || "")}</td></tr>`
      )
      .join("") +
    "</tbody>";

  $("edge-table").innerHTML =
    "<thead><tr><th>Edge</th><th>Relation</th><th>Source</th></tr></thead><tbody>" +
    ir.edges
      .map(
        (e) =>
          `<tr><td><code>${esc(short(e.source))}</code> → <code>${esc(short(e.target))}</code></td><td><span class="rel rel-${esc(e.relation)}">${esc(e.relation)}</span></td><td>${where(e.file, e.line, e.line)}</td></tr>`
      )
      .join("") +
    "</tbody>";

  document.addEventListener("click", (ev) => {
    const link = ev.target.closest(".src-link");
    if (!link) return;
    jumpTo(link.dataset.file, [Number(link.dataset.lo), Number(link.dataset.hi)]);
  });

  $("sample-edge").textContent = D.sample_edge_json;
  $("raw-mmd").setAttribute("data-mermaid-src", D.raw.mmd);
  $("raw-stats").textContent = `${ir.nodes.length} nodes · ${ir.edges.length} edges · ${D.raw.mmd.length.toLocaleString()} Mermaid chars`;

  // ---------- Step 3 + 4 ----------
  $("digest").textContent = D.digest;
  const specLines = D.curated.spec.split("\n");
  const invStart = specLines.findIndex((l) => l.includes("# Human-owned"));
  $("contract-yaml").textContent = specLines
    .slice(invStart)
    .map((l) => l.replace(/^  /, ""))
    .join("\n")
    .trimEnd();

  // ---------- Step 6 ----------
  $("views-yaml").textContent = D.curated.spec.trim();
  $("curated-mmd").setAttribute("data-mermaid-src", D.curated.mmd);
  const boxes = (D.curated.mmd.match(/^\s+n\d+\[/gm) || []).length;
  $("curated-stats").textContent = `5 gates passed · ${boxes} boxes in a package frame`;

  // ---------- Step 5: scenario explorer ----------
  const svg = $("toy-graph");
  const tabs = $("scenario-tabs");
  const NS = "http://www.w3.org/2000/svg";
  const W = 140;
  const H = 34;
  const NODES = {
    checkout_api: [320, 36],
    auth_guard: [320, 106],
    order_service: [320, 176],
    order_repo: [90, 256],
    retry_helper: [250, 256],
    postgres_driver: [90, 336],
    payment_service: [380, 336],
    log_util: [560, 336],
    stripe_client: [380, 416],
  };
  const PROTECTED = ["auth_guard", "stripe_client"];
  // Module-level import edges exactly as extracted (see the edge table above).
  const EDGES = ir.edges
    .filter((e) => e.relation === "imports")
    .map((e) => [short(e.source), short(e.target)])
    .filter(([a, b]) => NODES[a] && NODES[b]);

  function el(tag, attrs, parent) {
    const n = document.createElementNS(NS, tag);
    Object.entries(attrs || {}).forEach(([k, v]) => n.setAttribute(k, v));
    if (parent) parent.appendChild(n);
    return n;
  }

  const X_OFFSETS = {
    "order_service>order_repo": [-40, 0],
    "order_service>retry_helper": [-20, 0],
    "order_service>payment_service": [25, 0],
    "order_service>log_util": [55, 0],
    "retry_helper>payment_service": [30, -35],
  };

  function edgePath(a, b) {
    const [sx, sy] = NODES[a];
    const [tx, ty] = NODES[b];
    if (sy === ty) return `M ${sx + W / 2} ${sy} L ${tx - W / 2 - 6} ${ty}`;
    const [dx1, dx2] = X_OFFSETS[`${a}>${b}`] || [0, 0];
    const x1 = sx + dx1;
    const x2 = tx + dx2;
    const y1 = sy + H / 2;
    const y2 = ty - H / 2 - 6;
    const my = (y1 + y2) / 2;
    return `M ${x1} ${y1} C ${x1} ${my}, ${x2} ${my}, ${x2} ${y2}`;
  }

  const defs = el("defs", {}, svg);
  [["tg-arr", "tg-arrow"], ["tg-arr-hot", "tg-arrow-hot"]].forEach(([id, cls]) => {
    const m = el("marker", { id, viewBox: "0 0 10 10", refX: "1", refY: "5", markerWidth: "7", markerHeight: "7", orient: "auto-start-reverse" }, defs);
    el("path", { d: "M 0 0 L 10 5 L 0 10 z", class: cls }, m);
  });
  const groupLayer = el("g", {}, svg);
  const edgeLayer = el("g", {}, svg);
  const nodeLayer = el("g", {}, svg);

  const edgeEls = {};
  EDGES.forEach(([a, b]) => {
    edgeEls[`${a}>${b}`] = el("path", { d: edgePath(a, b), class: "tg-edge", "marker-end": "url(#tg-arr)" }, edgeLayer);
  });

  function addNode(id, x, y, extraCls) {
    const g = el("g", { class: `tg-node ${extraCls || ""}`.trim() }, nodeLayer);
    el("rect", { x: x - W / 2, y: y - H / 2, width: W, height: H, rx: 8 }, g);
    el("text", { x, y }, g).textContent = id;
    return g;
  }
  const nodeEls = {};
  Object.entries(NODES).forEach(([id, [x, y]]) => {
    const g = addNode(id, x, y, PROTECTED.includes(id) ? "protected" : "");
    if (PROTECTED.includes(id)) {
      el("text", { x: x + W / 2 + 8, y, class: "tg-tag" }, g).textContent = "protected";
    }
    nodeEls[id] = g;
  });
  const ghost = addNode("inventory_service ?", 560, 176, "ghost");

  function outputHtml(text) {
    return text
      .split("\n")
      .map((line) => {
        const l = esc(line);
        if (/PASSED/.test(line)) return `<span class="ok">${l}</span>`;
        if (/FAILED|\[ERROR\]|"code"/.test(line)) return `<span class="err">${l}</span>`;
        if (/^\s+Hint:|"repair_hint"/.test(line)) return `<span class="hint">${l}</span>`;
        return l;
      })
      .join("\n");
  }

  const TIDY = { log_util: "removed", retry_helper: "bypass", order_repo: "collapse", postgres_driver: "collapse" };
  const TEXT = {
    initial: {
      neutral: true,
      verdict: "BASE VIEW · 10 NODES (OVER 7-BOX BUDGET)",
      title: "Initial module view (before agent edits)",
      intent: "“Show the nine modules as extracted, with only hide_members active.”",
      why: "No agent rules have been added yet. All nine modules plus the checkout package frame are visible (10 nodes), which exceeds the human's 7-box budget—explaining why the agent needs to simplify the view.",
      states: {},
    },
    ok: {
      pass: true,
      verdict: "PASSES ALL 5 GATES",
      title: "Tidy the checkout view",
      intent: "“Logging is noise, the retry wrapper is plumbing, and the repository and its driver are one idea: persistence.”",
      why: "Every name matches a real module. Both protected nodes stay visible. checkout_api still reaches stripe_client, because bypassing retry_helper wires order_service straight to payment_service. Six components plus the package frame fit the budget of seven.",
      states: TIDY,
      group: ["order_repo", "postgres_driver", "Persistence"],
    },
    halluc: {
      verdict: "REFUSED · GATE 1 GROUNDING",
      title: "Invent a component",
      intent: "“Put the inventory service in its own box.” This code has no inventory service.",
      why: "Every name and glob must match something the extractor actually found. An agent cannot add a box by naming it. The hint offers the closest real symbol it can find, so the agent's next turn has something concrete to try.",
      states: {},
      ghost: true,
    },
    auth: {
      verdict: "REFUSED · GATE 2 BOUNDARIES",
      title: "Hide the auth check",
      intent: "“auth_guard is boring middleware. Drop it.”",
      why: "This edit is refused for two separate reasons. First, auth_guard is not a dead end: it sits in the middle of the chain, and bypass is the verb for that. Second, it is on the human's protected list, so no rule may make it disappear.",
      states: { auth_guard: "error" },
    },
    sever: {
      verdict: "REFUSED · GATES 2 + 3",
      title: "Drop the payment provider",
      intent: "“Third-party clients clutter the picture. Prune stripe_client and log_util.”",
      why: "Hiding log_util alone would be fine. Hiding stripe_client breaks the human's rule that checkout_api must still reach stripe_client. Gate 3 reports the exact path that would disappear, highlighted on the right.",
      states: { stripe_client: "error", log_util: "removed" },
    },
    cycle: {
      verdict: "REFUSED · GATE 3 TOPOLOGY",
      title: "Group unrelated things",
      intent: "“Put the entry point and the repository in one ‘edge layer’ box.”",
      why: "The merged box would import itself in a loop: Edge → auth_guard → order_service → Edge. The code has no such loop. Grouping may simplify a graph, but it may not add a cycle.",
      states: { checkout_api: "error", order_repo: "error" },
    },
    budget: {
      verdict: "REFUSED · GATE 4 BUDGET",
      title: "Too much on one page",
      intent: "These are the same rules that passed, but in this spec the human allows only four boxes.",
      why: "Gate 4 keeps diagrams small enough to read. The agent cannot ship a crowded view. It has to group more, or zoom in with scope-khop, until the view fits.",
      states: TIDY,
      group: ["order_repo", "postgres_driver", "Persistence"],
    },
  };

  function drawGroup(spec) {
    groupLayer.innerHTML = "";
    if (!spec) return;
    const [a, b, label] = spec;
    const xs = [NODES[a][0], NODES[b][0]];
    const ys = [NODES[a][1], NODES[b][1]];
    const x = Math.min(...xs) - W / 2 - 10;
    const y = Math.min(...ys) - H / 2 - 10;
    const w = Math.max(...xs) - Math.min(...xs) + W + 20;
    const h = Math.max(...ys) - Math.min(...ys) + H + 40;
    el("rect", { x, y, width: w, height: h, rx: 12, class: "tg-group" }, groupLayer);
    el("text", { x: x + 10, y: y + h - 8, class: "tg-group-label" }, groupLayer).textContent = label;
  }

  function show(key) {
    const t = TEXT[key];
    const data = D.scenarios[key];
    if (!t || !data) return;
    const mcp = JSON.parse(data.mcp_output);
    tabs.querySelectorAll(".seg-btn").forEach((b) => b.setAttribute("aria-selected", String(b.dataset.scenario === key)));

    const verdict = $("sc-verdict");
    verdict.textContent = t.verdict;
    verdict.className = `scenario-verdict ${t.pass ? "pass" : t.neutral ? "neutral" : "fail"}`;
    $("sc-title").textContent = t.title;
    $("sc-intent").textContent = t.intent;
    $("sc-spec-path").textContent = data.spec_path.replace("examples/checkout/archigram/", "");
    $("sc-cmd").textContent =
      key === "initial"
        ? "# (no agent rules yet — base rule only)\n- {op: prune_leaves, id: hide_members, node_id_globs: ['checkout.*.*'], direction: both}"
        : data.agent_rules + (key === "budget" ? "\n\n# …and in invariants:\nnode_budget: {min_count: 2, max_count: 4}" : "");
    $("sc-why").textContent = t.why;

    const extra = $("sc-out-extra");
    if (data.show_mcp) {
      $("sc-out-label").textContent = "mcp › validate_curation_spec(ir_json, spec_yaml)";
      $("sc-out").innerHTML = outputHtml(JSON.stringify(mcp, null, 2));
      extra.innerHTML = `<p class="drawer-note">Known bug: <code>${esc(data.cli_command)}</code> refuses this spec too, but reports the wrong reason:</p><pre>${outputHtml(data.cli_output)}</pre>`;
    } else {
      $("sc-out-label").textContent = data.cli_command;
      $("sc-out").innerHTML = outputHtml(data.cli_output);
      extra.innerHTML = "";
    }

    Object.entries(nodeEls).forEach(([id, g]) => {
      const base = PROTECTED.includes(id) ? "tg-node protected" : "tg-node";
      const st = t.states[id];
      g.setAttribute("class", st ? `${base} ${st}` : base);
    });
    ghost.setAttribute("class", t.ghost ? "tg-node ghost shown error" : "tg-node ghost");

    const hot = new Set();
    mcp.diagnostics.forEach((d) => {
      (d.witness_path || []).map(short).forEach((n, i, arr) => {
        if (i > 0) hot.add(`${arr[i - 1]}>${n}`);
      });
    });
    Object.entries(edgeEls).forEach(([k, p]) => {
      const [a, b] = k.split(">");
      const dim = t.states[a] === "removed" || t.states[b] === "removed";
      p.setAttribute("class", hot.has(k) ? "tg-edge hot" : dim ? "tg-edge dim" : "tg-edge");
      p.setAttribute("marker-end", hot.has(k) ? "url(#tg-arr-hot)" : "url(#tg-arr)");
    });
    drawGroup(t.group);
  }

  tabs.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-scenario]");
    if (btn) show(btn.dataset.scenario);
  });
  show("initial");
})();
