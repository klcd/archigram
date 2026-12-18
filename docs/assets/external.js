// External projects page. Data comes from window.ARCHIGRAM_EXTERNAL, generated
// by examples/build_site_data.py from real runs on the installed packages.
(function () {
  const D = window.ARCHIGRAM_EXTERNAL;
  const host = document.getElementById("projects");
  if (!D || !host) return;
  const esc = (s) =>
    String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");

  const ABOUT = {
    click: {
      title: "click — a module overview",
      blurb:
        "click is the library behind many Python command-line tools. The question for this view: what are its main parts, and how do they depend on each other? The spec groups 16 modules into eight labelled boxes and protects the testing helper, so it cannot be hidden.",
    },
    starlette: {
      title: "Starlette — the modules around routing",
      blurb:
        "Starlette is an ASGI web framework. The question for this view: what does routing depend on, and what depends on it? The spec zooms one hop around starlette.routing, groups seven low-level modules into one box, and hides two optional callers.",
    },
  };

  function lintHtml(text) {
    return text
      .split("\n")
      .map((line) => {
        const l = esc(line);
        if (/PASSED/.test(line)) return `<span class="ok">${l}</span>`;
        if (/\[ERROR\]|FAILED/.test(line)) return `<span class="err">${l}</span>`;
        if (/\[WARNING\]/.test(line)) return `<span class="warn">${l}</span>`;
        if (/^\s+Hint:/.test(line)) return `<span class="hint">${l}</span>`;
        return l;
      })
      .join("\n");
  }

  const kindsText = (o) =>
    Object.entries(o)
      .sort((a, b) => b[1] - a[1])
      .map(([k, v]) => `${v} ${k}`)
      .join(" · ");

  D.projects.forEach((p, i) => {
    const about = ABOUT[p.key] || { title: p.key, blurb: "" };
    const boxes = (p.mmd.match(/^\s+n\d+\[/gm) || []).length;
    const drawn = (p.mmd.match(/^\s+n\d+ -[.-]*->/gm) || []).length;
    const section = document.createElement("section");
    section.id = p.key;
    section.innerHTML = `
      <div class="wide-wrap">
        <div class="section-kicker">Field test ${i + 1} · ${esc(p.key)} ${esc(p.version)}</div>
        <h2>${esc(about.title)}</h2>
        <p class="section-lede">${esc(about.blurb)}</p>

        <div class="kpi-row">
          <div class="kpi"><b>${p.raw.nodes}</b><span>nodes extracted</span><small>${esc(kindsText(p.raw.kinds))}</small></div>
          <div class="kpi"><b>${p.raw.edges}</b><span>edges extracted</span><small>${esc(kindsText(p.raw.relations))}</small></div>
          <div class="kpi"><b>${p.raw.mermaid_chars.toLocaleString()}</b><span>Mermaid chars, uncurated</span><small>Gitea renders at most 5,000</small></div>
          <div class="kpi accent"><b>${boxes}</b><span>boxes after curation</span><small>${drawn} edges drawn</small></div>
        </div>

        <div class="extract-grid">
          <div>
            <div class="sc-label">${esc(p.spec_path)}</div>
            <pre class="mini-code spec-code">${esc(p.spec.trim())}</pre>
          </div>
          <div class="workbench" style="margin-top: 0;">
            <div class="result-head" style="padding: 1rem 1.25rem 0;">
              <span class="sc-label" style="margin: 0;">Compiled diagram (rendered live)</span>
            </div>
            <div class="mermaid-live-stage ext-stage" data-mermaid-src="${esc(p.mmd)}"></div>
          </div>
        </div>

        <div class="cli-drawer rounded">
          <div class="drawer-label">archigram lint &lt;site-packages&gt;/${esc(p.key)} --spec ${esc(p.spec_path)}</div>
          <pre>${lintHtml(p.lint.replace(/^.*?(?=ArchiGram 5-Gate)/s, ""))}</pre>
        </div>

        ${
          p.overflow_md
            ? `<details class="overflow-details">
                 <summary>The edges not drawn: companion table (${esc(p.key)}_overview.overflow.md)</summary>
                 <pre class="mini-code">${esc(p.overflow_md.trim())}</pre>
               </details>`
            : ""
        }
        <details class="overflow-details">
          <summary>The digest an agent would get for ${esc(p.key)}</summary>
          <pre class="mini-code digest">${esc(p.digest)}</pre>
        </details>
      </div>
    `;
    host.appendChild(section);
  });
})();
