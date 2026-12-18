// Loads Mermaid (+ ELK layouts) and renders every [data-mermaid-src] element.
// A classic script with dynamic import(), so pages also work when opened from disk
// (browsers refuse external type="module" scripts on file:// URLs).
(async function () {
  const MERMAID = "https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs";
  const ELK = "https://cdn.jsdelivr.net/npm/@mermaid-js/layout-elk@0/dist/mermaid-layout-elk.esm.min.mjs";
  let mermaid = null;
  try {
    const [m, elk] = await Promise.all([import(MERMAID), import(ELK)]);
    mermaid = m.default;
    mermaid.registerLayoutLoaders(elk.default);
  } catch (_) {
    try {
      mermaid = (await import(MERMAID)).default;
    } catch (__) {
      return;
    }
  }
  window.__mermaidInstance = mermaid;
  if (typeof window.__renderCentralMermaid === "function") {
    window.__renderCentralMermaid();
  }
})();
