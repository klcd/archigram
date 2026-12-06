# ADR-002: Packaging, Runtime Engine, Schema-Xref SSOT, and License Reconciliation

- **Status:** Accepted
- **Beads Issue:** `ArchiGram-mq8.1`
- **Related Issues:** `ArchiGram-mq8`, `ArchiGram-mq8.2`, `ArchiGram-mq8.3`, `ArchiGram-mq8.4`, `ArchiGram-126.2`
- **Extends:** [ADR-001: Hexagonal Feature-Sliced Stack, Nix/Direnv DevShell, and Fuzz/Perf Git Hooks](0001-hexagonal-stack-and-guardrails.md)

## Context

Per ADR-001, the ArchiGram codebase is built on **Python >= 3.12**, **`rustworkx`** (`PyDiGraph`), **Pydantic v2**, **Typer**, **FastMCP** (`mcp.server.mcpserver.MCPServer`), **`uv`**, and Nix (`flake.nix` + `devshell.nix`), and is licensed under the **MIT License** (`LICENSE`, `README.md`).

During PRD authoring for Phases 1–4, three specification divergences emerged between the implemented Python stack and earlier draft proposals:

1. **Distribution & AST Runtime:** PRD drafts referenced `@klcd/archigram` npm/`npx` distribution, `web-tree-sitter` WASM parsing, and TypeScript runtime assumptions, whereas the canonical engine runs on Python 3.12 + `rustworkx` via `uv` / `uvx`.
2. **Schema Cross-Reference (`schema-xref`) Target:** PRD drafts referenced TypeScript types for `schema-xref` validation, whereas all existing IR, curation spec, diagnostic, edit-trace, and MCP request models are implemented in Pydantic v2.
3. **License Metadata:** Earlier PRD drafts referenced `Apache-2.0`, whereas `LICENSE` and `README.md` specify `MIT`, and `pyproject.toml` does not yet declare explicit `license` or `classifiers` metadata under `[project]`.

Resolving these three questions before Phase 1 publication unblocks `ArchiGram-mq8.3` (stateful MCP, `SKILL.md`, `llms.txt`, and `schema-xref` CI gate) and `ArchiGram-126.2` (multi-language static `tree-sitter` AST ingestor).

## Decisions

### 1. Packaging & Runtime Strategy: Python `uvx` Canonical Core + Native `tree-sitter` Wheels + Optional `@klcd/archigram` Thin Wrapper

- **Canonical Compiler & Linter Engine:** Retain **Python >= 3.12 + `rustworkx` + Pydantic v2** as the single canonical graph compiler, structural reducer, SP-Poset trace compactor, 5-Gate semantic/topological linter, CLI Data Plane, and MCP Control Plane.
- **Multi-Language Static Ingestion (`ArchiGram-126.2`):** Adopt native Python **`tree-sitter`** wheels (C-ABI parser bindings and language grammar wheels for JS/TS, Python, Go, and Rust) inside a dedicated `archigram.features.*` slice rather than maintaining a split Rust/WASM (`web-tree-sitter`) + JS graph-engine fork.
- **Optional Node/npm Ergonomics (`@klcd/archigram`):** Publish `@klcd/archigram` on npm strictly as a **thin Node CLI launcher** that delegates execution to `uvx` (CLI subcommands and stdio MCP transport) without reimplementing any graph projection, `CurationSpecV1` reduction, or 5-Gate logic.
- **Target Package Coordinates:**
  - **PyPI Package:** `archigram` (`[project].name = "archigram"` in `pyproject.toml`, console script `archigram = "archigram.entrypoints.cli.app:main"`).
  - **Zero-Install Execution (`uvx`):** `uvx archigram ...` (once published to PyPI) or `uvx --from git+https://github.com/klcd/archigram archigram ...` (from Git source).
  - **Global CLI Installation:** `uv tool install archigram` (or `uv tool install git+https://github.com/klcd/archigram`).
  - **Source Repository:** `https://github.com/klcd/archigram`.
  - **Optional npm Wrapper:** `@klcd/archigram` (`npx @klcd/archigram ...` delegating to `uvx archigram ...`).

**Rationale & Trade-offs:**
- *Zero dual-engine semantic drift:* Maintaining a separate TypeScript/WASM graph compiler alongside Python `rustworkx` would duplicate topological reductions (`collapse_partition`, `k_hop_neighborhood`, `bypass_vertices`, `prune_leaves`, `R1–R6` + Series-Parallel poset lowering) and 5-Gate witness generation, creating ongoing parity bugs.
- *Performance without WASM marshaling:* `rustworkx` (Rust via PyO3) and native Python `tree-sitter` wheels execute at native speed without WASM linear-memory caps or JS-to-WASM boundary serialization overhead when indexing large repositories.
- *Interactive browser viewing without WASM:* End-user interactive exploration is delivered via standalone, offline-capable HTML+SVG artifacts (`ArchiGram-mq8.4`), eliminating any requirement to ship the compiler inside browser WASM.
- *Trade-off accepted:* Invoking `npx @klcd/archigram` assumes `uv` (or Python >= 3.12) is available on the host environment, rather than running pure JavaScript with zero system prerequisites.

### 2. Schema-Xref Single Source of Truth: Pydantic v2 -> Deterministic JSON Schema

- **Canonical Single Source of Truth (SSOT):** All schema contracts live exclusively in **Pydantic v2** models in Python:
  - `CurationSpecV1` (`src/archigram/domain/spec.py`)
  - `LintDiagnostic` (`src/archigram/domain/diagnostics.py`)
  - `AgentEditTraceIR` (`src/archigram/domain/edit_trace.py`)
  - `CurationMutationRequest` (`src/archigram/entrypoints/mcp/server.py`)
  - `QualityProfile` (Phase 1 domain contract in `ArchiGram-mq8.2` defining `draft` / `strict` quality profile semantics)
- **JSON Schema Interchange & `schema-xref` CI Gate (`ArchiGram-mq8.3`):**
  - Export canonical schemas deterministically to **JSON Schema** via Pydantic v2 (`model_json_schema()` / `TypeAdapter.json_schema()` with deterministic key ordering).
  - The `schema-xref` CI gate checks parameter names, types, defaults, and `Literal`/`Enum` values across the canonical Pydantic v2 / JSON Schema definitions, FastMCP (`MCPServer`) tool definitions, `SKILL.md`, `llms.txt`, and `llms-full.txt`, failing immediately on any drift.
- **TypeScript Definitions (Derived Only):** If `@klcd/archigram` or downstream JS/TS tooling needs TypeScript `.d.ts` definitions, they MUST be generated from the exported JSON Schema—never hand-authored as a second source of truth.

**Rationale & Trade-offs:**
- *Single validation & fuzzing source:* Pydantic v2 already governs runtime YAML/JSON parsing, MCP tool schemas, and Hypothesis property-based fuzzing. Deriving JSON Schema and cross-checking docs/tools directly against Pydantic removes manual TypeScript-to-Python synchronization.
- *Trade-off accepted:* `schema-xref` runs inside the existing Python `uv` verification pipeline (`./scripts/verify.sh`) rather than a Node/`tsc` pipeline, keeping CI hermetic and consistent with ADR-001.

### 3. License Reconciliation: Standardize on `MIT`

- **Decision:** Standardize on the **`MIT`** license across the entire ArchiGram project (`LICENSE`, `pyproject.toml`, `README.md`, and the optional `@klcd/archigram` npm wrapper `package.json` `"license": "MIT"`), reconciling and retiring earlier PRD `Apache-2.0` draft references.

**Rationale & Trade-offs:**
- *No relicensing churn:* Root `LICENSE` (`MIT License`, Copyright (c) 2026 Cedric Klinkert) and `README.md` (`License: MIT` badge) already declare `MIT`. Confirming `MIT` avoids header rewrites and contributor relicensing steps prior to Phase 1 publication.
- *Broad ecosystem compatibility:* `MIT` is permissive and one-way compatible with `Apache-2.0` downstream consumers while matching `rustworkx`, `Pydantic`, and `Typer` ecosystem norms.
- *Trade-off accepted:* `MIT` does not include `Apache-2.0`'s explicit patent-grant and patent-retaliation clauses; this is acceptable for the project's pre-1.0 scope.

## Consequences & Coordinator Follow-Up

1. **Unblocked Downstream Beads:**
   - `ArchiGram-mq8.3` (`schema-xref`, stateful MCP, `SKILL.md`, `llms.txt`) targets Pydantic v2 / JSON Schema SSOT and `uvx` / optional `@klcd/archigram` stdio invocation.
   - `ArchiGram-126.2` (`tree-sitter` ingestor) uses native Python `tree-sitter` wheels inside a strictly isolated feature slice.
2. **Required Coordinator Alignment in `pyproject.toml`:**
   - Because `pyproject.toml` is guardrail-protected for worker branches (`scripts/check-guardrails.py`), the coordinator should add explicit MIT license metadata under `[project]` in `pyproject.toml` upon merging this ADR:

```toml
license = { file = "LICENSE" }
classifiers = [
    "License :: OSI Approved :: MIT License",
    "Programming Language :: Python :: 3",
    "Programming Language :: Python :: 3.12",
]
```
