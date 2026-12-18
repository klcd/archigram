// ArchiGram dogfood page widgets: triage explorer, animated views, theme preview.
(function () {
      const { syncAllDualModeSvgs, renderCentralMermaid } = window.ArchiGram;

      const TRIAGE_DATA = {
        structural: {
          rawSummary: "Raw: 342 nodes / 495 edges (51,814 Mermaid chars — 10× over 5k limit)",
          curatedSummary: "Curated: 17 nodes / 12 edges (1,643 Mermaid chars · 5-Gate PASSED)",
          pills: [
            { cls: "remove", text: "[REMOVE] 310" },
            { cls: "bypass", text: "[BYPASS] 1" },
            { cls: "collapse", text: "[COLLAPSE] 20" },
            { cls: "keep", text: "[KEEP] 11" }
          ],
          stages: {
            "1": {
              label: "Stage 1 · Raw AST Graph",
              meta: "342 nodes · 51,814 chars",
              src: "../architecture/diagrams/showcase_cli_triage.1_original.d2.svg",
              caption: "Unedited deterministic Python AST extraction of src/archigram (342 symbols, 495 edges). Honest, complete, and completely unreadable at a glance."
            },
            "2": {
              label: "Stage 2 · Triage Overlay",
              meta: "Computed Action Map",
              src: "../architecture/diagrams/showcase_cli_triage.2_triage.d2.svg",
              caption: "Before removing a single node, archigram triage highlights every symbol on the raw graph: Crimson [REMOVE], Amber [BYPASS], Violet [COLLAPSE], and Emerald [KEEP]."
            },
            "3": {
              label: "Stage 3 · 5-Gate Curated View",
              meta: "17 nodes · 1,643 chars",
              src: "../architecture/diagrams/showcase_cli_triage.3_curated.d2.svg",
              caption: "Final compiled view after CLI-only scope, leaf-pruning, bypass, and partition-collapse rules—passing all 5 formal gates and fitting comfortably under 5,000 Mermaid chars."
            }
          },
          cli: [
            "# 1. A program extracts the AST. The view is curated with CLI rules",
            "#    (abridged; the full spec is docs/architecture/showcase-structural-views.yaml):",
            "SPEC=docs/architecture/showcase-structural-views.yaml",
            "uv run archigram curate init $SPEC -v showcase_cli_triage -t \"CLI Triage\" -r d2 --variant architecture",
            "uv run archigram curate scope-khop $SPEC -v showcase_cli_triage -f archigram.entrypoints.cli.pipeline",
            "uv run archigram curate prune-leaves $SPEC -v showcase_cli_triage --id prune_ns_stubs \\",
            "  -g archigram -g archigram.entrypoints -g archigram.entrypoints.cli -g archigram.features",
            "uv run archigram curate bypass $SPEC -v showcase_cli_triage --id splice_reexport_barrels \\",
            "  -g archigram.ports -g archigram.ports.contracts -g archigram.domain --max-fanout 250",
            "uv run archigram curate collapse $SPEC -v showcase_cli_triage --id fold_ingestors \\",
            "  --target ingestor_slices --label \"Ingestor Slices (5 Extractors)\" -g \"archigram.features.ingest_*\"",
            "# ...plus collapse rules for reducers, linters, emitters, domain core and CLI commands",
            "",
            "# 2. Render the 3-stage comparison and check it against the committed SVGs:",
            "uv run archigram triage src/archigram --spec $SPEC \\",
            "  --view showcase_cli_triage --out-dir docs/architecture/diagrams --check"
          ].join("\n")
        },
        trace: {
          rawSummary: "Raw: 15 participants / 193 spans (9,957 Mermaid chars — exceeds 5k limit)",
          curatedSummary: "Curated: 15 participants / 49 spans (3,721 Mermaid chars · 5-Gate PASSED)",
          pills: [
            { cls: "remove", text: "[REMOVE] 0" },
            { cls: "collapse", text: "[FOLD R1–R6] 144" },
            { cls: "keep", text: "[KEEP] 49" }
          ],
          stages: {
            "1": {
              label: "Stage 1 · Raw sys.monitoring Trace",
              meta: "193 call events · 9,957 chars",
              src: "../architecture/diagrams/showcase_trace_triage.1_original.d2.svg",
              caption: "Uncompacted Python sys.monitoring execution trace across compile_and_lint_pipeline and 3-turn run_propose_loop (193 call spans)."
            },
            "2": {
              label: "Stage 2 · Loop & Fan-Out Triage",
              meta: "144 Spans Marked for R1–R6 Folding",
              src: "../architecture/diagrams/showcase_trace_triage.2_triage.d2.svg",
              caption: "Triage projection highlighting the 144 repetitive loop and fan-out call spans folded by deterministic R1–R6 + Series-Parallel poset rules vs. 49 representative spans."
            },
            "3": {
              label: "Stage 3 · Compacted Sequence",
              meta: "49 spans · 3,721 chars",
              src: "../architecture/diagrams/showcase_trace_triage.3_curated.d2.svg",
              caption: "Compacted interaction trace preserving 100% of backing provenance IDs, causal happens-before order, and async fire-and-forget semantics."
            }
          },
          cli: [
            "# 1. Configure R1-R6 trace compaction for the view via the CLI:",
            "SPEC=docs/architecture/showcase-trace-views.yaml",
            "uv run archigram curate init $SPEC -v showcase_trace_triage -t \"UML 2.5 Behavioral Auto\" \\",
            "  --ir-mode interaction_trace -r d2",
            "uv run archigram curate trace-config $SPEC -v showcase_trace_triage --max-depth 2 --fold-loops --fold-parallel",
            "",
            "# 2. Render the 3-stage trace triage and check it against the committed SVGs:",
            "uv run archigram triage docs/architecture/traces/pipeline-and-repair.ir.json \\",
            "  --spec $SPEC --view showcase_trace_triage --out-dir docs/architecture/diagrams --check"
          ].join("\n")
        }
      };

      const ANIM_VIEWS = {
        steps: {
          file: "l3_runtime_pipeline_steps_d2.d2.svg",
          src: "../architecture/diagrams/l3_runtime_pipeline_steps_d2.d2.svg",
          title: "Step-by-Step Pipeline & Self-Repair Playback"
        },
        sequence: {
          file: "l3_runtime_pipeline_d2.d2.svg",
          src: "../architecture/diagrams/l3_runtime_pipeline_d2.d2.svg",
          title: "Live Self-Hosted Sequence Trace (R1–R6 Compacted)"
        },
        activity: {
          file: "showcase_uml_activity_d2.d2.svg",
          src: "../architecture/diagrams/showcase_uml_activity_d2.d2.svg",
          title: "Animated UML 2.5 Activity Swimlane Flow"
        },
        communication: {
          file: "showcase_uml_communication_d2.d2.svg",
          src: "../architecture/diagrams/showcase_uml_communication_d2.d2.svg",
          title: "Animated UML 2.5 Communication & Message Graph"
        },
        state: {
          file: "showcase_uml_state_d2.d2.svg",
          src: "../architecture/diagrams/showcase_uml_state_d2.d2.svg",
          title: "Animated UML 2.5 Derived State Machine"
        }
      };

      const DUAL_SVG_VIEWS = {
        d2class: {
          title: "l2c_oop_syntax_validators_d2.d2.svg (D2 shape: class)",
          src: "../architecture/diagrams/l2c_oop_syntax_validators_d2.d2.svg"
        },
        dot: {
          title: "l0_hexagonal_rings_dot.dot.svg (Graphviz DOT Dual-Mode)",
          src: "../architecture/diagrams/l0_hexagonal_rings_dot.dot.svg"
        }
      };

      let activeDataset = "structural";
      let activeStage = "compare";

      const metricsEl = document.getElementById("triage-metrics");
      const viewportEl = document.getElementById("triage-viewport");
      const cliEl = document.getElementById("triage-cli");

      function renderTriage() {
        const data = TRIAGE_DATA[activeDataset];
        const pillsHtml = data.pills
          .map((p) => `<span class="pill ${p.cls}">${p.text}</span>`)
          .join("");
        metricsEl.innerHTML = `
          <div>
            <span class="pill neutral">${data.rawSummary}</span>
            <span style="margin: 0 0.35rem; color: var(--ink-faint);">→</span>
            <span class="pill keep">${data.curatedSummary}</span>
          </div>
          <div class="pill-row">${pillsHtml}</div>
        `;
        cliEl.textContent = data.cli;

        if (activeStage === "compare") {
          const cards = ["1", "2", "3"]
            .map((k) => {
              const st = data.stages[k];
              return `
                <div class="film-card">
                  <div class="film-card-head">
                    <strong>${st.label}</strong>
                    <span>${st.meta}</span>
                  </div>
                  <img
                    data-dual-svg
                    data-canonical-src="${st.src}"
                    src="${st.src}"
                    alt="${st.label}"
                    data-zoom-src="${st.src}"
                    data-zoom-title="${st.label} (${st.meta})"
                  />
                </div>
              `;
            })
            .join("");
          viewportEl.innerHTML = `
            <div class="triage-filmstrip">${cards}</div>
            <p class="stage-caption">
              Click any stage above to open the zoom/pan inspector—or select Stage 1, 2, or 3 in the toolbar for a full-size view.
            </p>
          `;
        } else {
          const st = data.stages[activeStage];
          viewportEl.innerHTML = `
            <img
              class="triage-single-img"
              data-dual-svg
              data-canonical-src="${st.src}"
              src="${st.src}"
              alt="${st.label}"
              data-zoom-src="${st.src}"
              data-zoom-title="${st.label} (${st.meta})"
            />
            <p class="stage-caption">${st.caption}</p>
          `;
        }
        syncAllDualModeSvgs();
      }

      document.querySelectorAll("[data-dataset]").forEach((btn) => {
        btn.addEventListener("click", () => {
          activeDataset = btn.getAttribute("data-dataset");
          document.querySelectorAll("[data-dataset]").forEach((b) =>
            b.setAttribute("aria-selected", String(b === btn))
          );
          renderTriage();
        });
      });

      document.querySelectorAll("[data-stage]").forEach((btn) => {
        btn.addEventListener("click", () => {
          activeStage = btn.getAttribute("data-stage");
          document.querySelectorAll("[data-stage]").forEach((b) =>
            b.setAttribute("aria-selected", String(b === btn))
          );
          renderTriage();
        });
      });

      renderTriage();

      // Animated view switcher
      const animFileEl = document.getElementById("anim-filename");
      const animImgEl = document.getElementById("anim-img");
      const animCanvasEl = document.getElementById("anim-canvas");
      const animZoomBtn = document.getElementById("anim-zoom-btn");

      document.querySelectorAll("[data-anim]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const key = btn.getAttribute("data-anim");
          const item = ANIM_VIEWS[key];
          document.querySelectorAll("[data-anim]").forEach((b) =>
            b.setAttribute("aria-selected", String(b === btn))
          );
          animFileEl.textContent = item.file;
          animImgEl.setAttribute("data-canonical-src", item.src);
          animImgEl.src = item.src;
          animImgEl.alt = item.title;
          animCanvasEl.setAttribute("data-zoom-src", item.src);
          animCanvasEl.setAttribute("data-zoom-title", item.title);
          animZoomBtn.setAttribute("data-zoom-src", item.src);
          animZoomBtn.setAttribute("data-zoom-title", item.title);
          syncAllDualModeSvgs();
        });
      });

      // Central Dual-Mode Governance tab switcher
      const dualTitleEl = document.getElementById("dual-preview-title");
      const dualMmdEl = document.getElementById("dual-mermaid-stage");
      const dualSvgEl = document.getElementById("dual-svg-stage");

      document.querySelectorAll("[data-dual-tab]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const tab = btn.getAttribute("data-dual-tab");
          document.querySelectorAll("[data-dual-tab]").forEach((b) =>
            b.setAttribute("aria-selected", String(b === btn))
          );
          if (tab === "mermaid") {
            dualTitleEl.textContent = "l0_hexagonal_rings_mermaid.mmd (Central Theme)";
            dualMmdEl.style.display = "flex";
            dualSvgEl.style.display = "none";
            renderCentralMermaid();
          } else {
            const view = DUAL_SVG_VIEWS[tab];
            dualTitleEl.textContent = view.title;
            dualMmdEl.style.display = "none";
            dualSvgEl.style.display = "block";
            dualSvgEl.setAttribute("data-canonical-src", view.src);
            dualSvgEl.setAttribute("data-zoom-src", view.src);
            dualSvgEl.setAttribute("data-zoom-title", view.title);
            syncAllDualModeSvgs();
          }
        });
      });

    })();
