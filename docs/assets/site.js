// Shared behaviour for every ArchiGram page: theme switch, dual-mode SVGs,
// live Mermaid rendering, copy buttons and the zoom/pan lightbox.
(function () {
      // Theme & Dual-Mode SVG Controller
      let activeThemeChoice = "auto";
      try {
        const saved = localStorage.getItem("archigram-theme");
        if (saved === "light" || saved === "dark" || saved === "auto") {
          activeThemeChoice = saved;
        }
      } catch (_) {}

      const svgRawCache = new Map();
      const svgBlobCache = new Map();

      function effectiveColorMode() {
        if (activeThemeChoice === "light" || activeThemeChoice === "dark") {
          return activeThemeChoice;
        }
        return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
      }

      async function resolveSvgUrlForMode(canonicalSrc, choice) {
        if (!canonicalSrc || choice === "auto" || !canonicalSrc.endsWith(".svg")) {
          return canonicalSrc;
        }
        const key = canonicalSrc + "::" + choice;
        if (svgBlobCache.has(key)) {
          return svgBlobCache.get(key);
        }
        try {
          let rawSvg = svgRawCache.get(canonicalSrc);
          if (!rawSvg) {
            const resp = await fetch(canonicalSrc);
            if (!resp.ok) return canonicalSrc;
            rawSvg = await resp.text();
            svgRawCache.set(canonicalSrc, rawSvg);
          }
          const replacement = choice === "dark" ? "(min-width: 0px)" : "(max-width: 0px)";
          const rewritten = rawSvg.replace(/\(prefers-color-scheme:\s*dark\)/gi, replacement);
          const blobUrl = URL.createObjectURL(new Blob([rewritten], { type: "image/svg+xml" }));
          svgBlobCache.set(key, blobUrl);
          return blobUrl;
        } catch (_) {
          return canonicalSrc;
        }
      }

      function syncAllDualModeSvgs() {
        document.querySelectorAll("img[data-dual-svg]").forEach((img) => {
          let canonical = img.getAttribute("data-canonical-src");
          if (!canonical) {
            canonical = img.getAttribute("src") || "";
            img.setAttribute("data-canonical-src", canonical);
          }
          resolveSvgUrlForMode(canonical, activeThemeChoice).then((resolvedUrl) => {
            if (img.getAttribute("data-canonical-src") === canonical) {
              img.src = resolvedUrl;
            }
          });
        });
      }

      function renderCentralMermaid() {
        if (window.ArchiGramMermaidTheme && window.__mermaidInstance) {
          window.ArchiGramMermaidTheme
            .renderAll(window.__mermaidInstance, "[data-mermaid-src]", effectiveColorMode())
            .catch(() => {});
        }
      }
      window.__renderCentralMermaid = renderCentralMermaid;

      function applyThemeChoice(choice, persist) {
        activeThemeChoice = choice;
        const root = document.documentElement;
        if (choice === "light" || choice === "dark") {
          root.setAttribute("data-theme", choice);
        } else {
          root.removeAttribute("data-theme");
        }
        document.querySelectorAll("[data-theme-choice]").forEach((btn) => {
          btn.setAttribute("aria-pressed", String(btn.getAttribute("data-theme-choice") === choice));
        });
        if (persist) {
          try {
            localStorage.setItem("archigram-theme", choice);
          } catch (_) {}
        }
        syncAllDualModeSvgs();
        renderCentralMermaid();
      }

      document.querySelectorAll("[data-theme-choice]").forEach((btn) => {
        btn.addEventListener("click", () => {
          applyThemeChoice(btn.getAttribute("data-theme-choice") || "auto", true);
        });
      });

      window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
        if (activeThemeChoice === "auto") {
          renderCentralMermaid();
        }
      });

      window.ArchiGram = {
        syncAllDualModeSvgs,
        renderCentralMermaid,
        resolveSvgUrlForMode,
        effectiveColorMode,
      };

      applyThemeChoice(activeThemeChoice, false);

      // Examples dropdown: close on outside click, on Escape, and after choosing an item.
      document.querySelectorAll(".nav-menu").forEach((menu) => {
        document.addEventListener("click", (e) => {
          if (menu.open && !menu.contains(e.target)) menu.open = false;
        });
        document.addEventListener("keydown", (e) => {
          if (e.key === "Escape" && menu.open) {
            menu.open = false;
            menu.querySelector("summary").focus();
          }
        });
        menu.querySelectorAll("a").forEach((a) => a.addEventListener("click", () => (menu.open = false)));
      });

      // Copy button
      document.querySelectorAll("[data-copy-target]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const target = document.getElementById(btn.getAttribute("data-copy-target"));
          if (!target || !navigator.clipboard) return;
          navigator.clipboard.writeText(target.textContent.trim()).then(() => {
            const prev = btn.textContent;
            btn.textContent = "Copied!";
            setTimeout(() => {
              btn.textContent = prev;
            }, 1400);
          });
        });
      });

      // Fullscreen Zoom/Pan Lightbox
      const lb = document.getElementById("lightbox");
      if (!lb) return;
      const lbImg = document.getElementById("lb-img");
      const lbTitle = document.getElementById("lb-title");
      const lbStage = document.getElementById("lb-stage");
      const lbZoomLabel = document.getElementById("lb-zoom-label");
      let scale = 1;
      let panX = 0;
      let panY = 0;
      let dragging = false;
      let startX = 0;
      let startY = 0;

      function applyTransform() {
        lbImg.style.transform = `translate(${panX}px, ${panY}px) scale(${scale})`;
        lbZoomLabel.textContent = `${Math.round(scale * 100)}%`;
      }

      function openLightbox(src, title) {
        lbTitle.textContent = title || "Diagram Inspector";
        scale = 1;
        panX = 0;
        panY = 0;
        applyTransform();
        lb.classList.add("open");
        resolveSvgUrlForMode(src, activeThemeChoice).then((resolved) => {
          lbImg.src = resolved;
        });
      }

      function closeLightbox() {
        lb.classList.remove("open");
        lbImg.src = "";
      }

      document.addEventListener("click", (e) => {
        const trigger = e.target.closest("[data-zoom-src]");
        if (trigger) {
          openLightbox(
            trigger.getAttribute("data-zoom-src"),
            trigger.getAttribute("data-zoom-title")
          );
        }
      });

      document.getElementById("lb-close").addEventListener("click", closeLightbox);
      document.getElementById("lb-zoom-in").addEventListener("click", () => {
        scale = Math.min(12, scale * 1.35);
        applyTransform();
      });
      document.getElementById("lb-zoom-out").addEventListener("click", () => {
        scale = Math.max(0.4, scale / 1.35);
        applyTransform();
      });
      document.getElementById("lb-zoom-reset").addEventListener("click", () => {
        scale = 1;
        panX = 0;
        panY = 0;
        applyTransform();
      });

      lbStage.addEventListener(
        "wheel",
        (e) => {
          e.preventDefault();
          const factor = e.deltaY < 0 ? 1.18 : 1 / 1.18;
          scale = Math.min(12, Math.max(0.4, scale * factor));
          applyTransform();
        },
        { passive: false }
      );

      lbStage.addEventListener("pointerdown", (e) => {
        if (e.target.closest("button")) return;
        dragging = true;
        startX = e.clientX - panX;
        startY = e.clientY - panY;
        lbStage.classList.add("dragging");
      });

      window.addEventListener("pointermove", (e) => {
        if (!dragging) return;
        panX = e.clientX - startX;
        panY = e.clientY - startY;
        applyTransform();
      });

      window.addEventListener("pointerup", () => {
        dragging = false;
        lbStage.classList.remove("dragging");
      });

      window.addEventListener("keydown", (e) => {
        if (e.key === "Escape" && lb.classList.contains("open")) {
          closeLightbox();
        }
      });
})();
