---
name: archigram
description: Artifact-first architecture projection, closed-world CurationSpecV1 mutation, 5-Gate mathematical verification, and deterministic diagram compilation via ArchiGram CLI & stateful MCP.
---

# ArchiGram Agent Skill (Artifact-First Architecture Composition)

ArchiGram compiles ground-truth software graphs (`structural_graph`) and concurrent execution traces (`interaction_trace`) into bounded, 5-Gate-verified diagrams (`mermaid`, `d2`, `plantuml`, `likec4`, `dot`, `html`).

**Core invariant:** Never hand-author raw `.dot`, `.mmd`, `.d2`, `.puml`, or `.c4` diagram syntax, and never bypass locked `view.invariants`. Always start by projecting cached Canonical IR artifacts, inspect digests and Node Cards, mutate specs strictly through closed-world operators, and compile deterministically.

---

## 1. Artifact-First Composition Workflow

1. **Project First (`archigram_project`, `max_nodes=12` default):**
   Call `archigram_project(source_path, scope=None, depth=2, max_nodes=12, session_id="default", include_edge_rollups=True, quality=None)` before inspecting raw files or writing rules.
   - When the raw graph exceeds `max_nodes`, `archigram_project` selects **8–12 core nodes** ranked by cached PageRank and degree centrality, emits rolled-up **Node Cards** (`ContainerNodeCardRollup` with `hidden_member_ids`, `edge_count_by_relation`, and `top_signatures`), and includes `SPPosetSummary` stats (`series`, `parallel`, `prime`) for `interaction_trace` inputs.
   - Repeated/incremental queries in the same `session_id` reuse the in-memory `StatefulMcpSessionStore` cache (no redundant AST/DOT re-ingestion).

2. **Inspect Structural/Trace Digest (`inspect_source_digest`):**
   Call `inspect_source_digest(source_path, max_tokens=3800, session_id="default")` to review Louvain clusters, centrality hubs, candidate leaf sinks (`prune_leaves`), wrapper chains (`bypass_vertices`), and `R5`/`R6` concurrency hotspots.

3. **Mutate Strictly via Closed-World Rules (`mutate_curation_spec` / `apply_curation_rule_op`):**
   - Start with `dry_run=True` and `source_path` set so Gates 1–5 evaluate before any disk write.
   - Allowed closed-world `op` values: `prune_leaves`, `bypass_vertices` (`bypass_intermediate`), `collapse_partition` (`collapse_subgraphs`), `delete_rule`, `set_scope`, `set_trace_compaction`, `set_simplify`.
   - `view.invariants` (`protected_nodes`, `preserve_reachability`, `require_reachability`, `node_budget`, `edge_budget_max`) are locked against MCP tampering (`FORBIDDEN_INVARIANT_MUTATION`).
   - Use `get_session_edit_trace(session_id="default")` to inspect the SP-Poset `AgentEditTraceIR` audit trail and `LayoutDiagnosticReceipt` (`supportedFixes`).

4. **Validate with Quality Profiles (`--quality draft|strict`):**
   - `draft`: semantic/topological Gates 1–3 remain blocking errors; Gate 4/5 budget or formatting findings downgrade to warnings for rapid iteration.
   - `strict`: zero errors and zero warnings allowed across all 5 Gates.

5. **Compile & Verify Deterministic Outputs (`archigram apply` / `archigram html` / `archigram schema-xref`):**
   - Compile diagrams & check zero drift: `uv run archigram apply <source> --spec <views.yaml> --out-dir <dir> [--quality draft|strict] [--check]`
   - Emit standalone offline interactive HTML+SVG (`<300 KB`): `uv run archigram html render <ir.json> --out <view.html>`
   - Verify companion docs, schemas, and MCP tools stay in sync: `uv run archigram schema-xref --root .`

---

## 2. Search & Symbol Disambiguation

- **Targeted `scope` on `archigram_project`:**
  - Pass a substring (e.g., `scope="mcp"`) or hierarchical glob (e.g., `scope="archigram.entrypoints.mcp.*"`) with `depth` (`0..6`, default `2`) to expand a k-hop neighborhood around matching symbols before ranking to `max_nodes` (`1..50`, default `12`).
  - If `scope` yields 0 matches, `truncation_note` reports the miss so you can widen `scope` or omit it to inspect top PageRank hubs.
- **Disambiguating `KHopNeighborhoodScope` vs. Rule Globs:**
  - Use exact Canonical IR `symbol_id`s in `focal_nodes` and `protected_nodes` (inspect `nodes[].node_id` or `node_cards[].hidden_member_ids` from `archigram_project`).
  - Use `*` for single-segment wildcards and `**` for multi-segment hierarchical globs in `prune_leaves` / `bypass_vertices` / `collapse_partition` so `ZERO_MATCH_GLOB` (Gate 1) and `PROTECTED_NODE_DROPPED` (Gate 2) are avoided.

---

## 3. Stateful MCP Server Transports (`stdio` & opt-in HTTP)

- Default stdio (recommended for local IDE/CLI agents):
  `uvx archigram mcp --source-root .` (or `uv run archigram mcp --source-root . --include-edit-trace`)
- Opt-in local HTTP (`streamable-http` default on `127.0.0.1:8765`, or `sse`):
  `uv run archigram mcp --serve --transport streamable-http --host 127.0.0.1 --port 8765`

---

## 4. Canonical Parameter & Enum Reference

### MCP Tools (`create_isolated_mcp_server`)

| Tool | Required Args | Optional Args & Defaults |
| --- | --- | --- |
| `archigram_project` | `source_path` | `scope=null`, `depth=2`, `max_nodes=12`, `session_id="default"`, `include_edge_rollups=true`, `quality=null` |
| `inspect_source_digest` | `source_path` | `max_tokens=3800`, `session_id="default"` |
| `mutate_curation_spec` | `spec_path`, `view_id`, `op`, `params_json` | `source_path=null`, `dry_run=true`, `quality=null` |
| `get_session_edit_trace` | — | `session_id="default"` |

### Canonical Enums

- **`QualityProfile`**: `draft`, `strict`
- **`TargetRenderer`**: `mermaid`, `d2`, `plantuml`, `likec4`, `dot`, `html`
- **`IRMode`**: `structural_graph`, `interaction_trace`
- **`EdgeRelation`**: `imports`, `calls`, `writes_data`, `reads_data`, `inherits`, `implements`, `composes`, `aggregates`, `associates`, `async_spawn`, `fork_join`
- **`McpTransport`**: `stdio`, `streamable-http`, `sse`

### Canonical Pydantic v2 Models

- **`ProjectRequest`**: `source_path` (req), `scope=null`, `depth=2`, `max_nodes=12`, `session_id="default"`, `include_edge_rollups=true`, `quality=null`
- **`CurationMutationRequest`**: `spec_path` (req), `view_id` (req), `op` (req), `params_json` (req), `source_path=null`, `dry_run=true`, `quality=null`
- **`CurationSpecV1`**: `schema_version="1.0"`, `global_abstractions=[]`, `views=[]`, `metadata={}`
- **`LintDiagnostic`**: `gate` (req), `severity` (req), `code` (req), `message` (req), `repair_hint` (req), `rule_id=null`, `view_id=null`, `offending_symbols=[]`, `witness_path=[]`, `subject=null`, `evidence={}`, `supported_fixes=[]`
- **`LayoutDiagnosticReceipt`**: `gate_id` (req), `severity` (req), `code` (req), `message` (req), `subject` (req), `repair_hint` (req), `evidence={}`, `supported_fixes=[]` (alias `supportedFixes`)

---

## 5. Canonical Schema Contract (Verified by `archigram schema-xref`)

<!-- archigram-schema-contract:start -->
```json
{
  "enums": {
    "EdgeRelation": [
      "imports",
      "calls",
      "writes_data",
      "reads_data",
      "inherits",
      "implements",
      "composes",
      "aggregates",
      "associates",
      "async_spawn",
      "fork_join"
    ],
    "IRMode": [
      "structural_graph",
      "interaction_trace"
    ],
    "McpTransport": [
      "stdio",
      "streamable-http",
      "sse"
    ],
    "QualityProfile": [
      "draft",
      "strict"
    ],
    "TargetRenderer": [
      "mermaid",
      "d2",
      "plantuml",
      "likec4",
      "dot",
      "html"
    ]
  },
  "mcp_tools": {
    "archigram_project": {
      "params": {
        "depth": {
          "alias": null,
          "default": 2,
          "has_default": true,
          "required": false,
          "type": "integer"
        },
        "include_edge_rollups": {
          "alias": null,
          "default": true,
          "has_default": true,
          "required": false,
          "type": "boolean"
        },
        "max_nodes": {
          "alias": null,
          "default": 12,
          "has_default": true,
          "required": false,
          "type": "integer"
        },
        "quality": {
          "alias": null,
          "default": null,
          "has_default": true,
          "required": false,
          "type": "QualityProfile | null"
        },
        "scope": {
          "alias": null,
          "default": null,
          "has_default": true,
          "required": false,
          "type": "string | null"
        },
        "session_id": {
          "alias": null,
          "default": "default",
          "has_default": true,
          "required": false,
          "type": "string"
        },
        "source_path": {
          "alias": null,
          "default": null,
          "has_default": false,
          "required": true,
          "type": "string"
        }
      },
      "required": [
        "source_path"
      ]
    },
    "get_session_edit_trace": {
      "params": {
        "session_id": {
          "alias": null,
          "default": "default",
          "has_default": true,
          "required": false,
          "type": "string"
        }
      },
      "required": []
    },
    "inspect_source_digest": {
      "params": {
        "max_tokens": {
          "alias": null,
          "default": 3800,
          "has_default": true,
          "required": false,
          "type": "integer"
        },
        "session_id": {
          "alias": null,
          "default": "default",
          "has_default": true,
          "required": false,
          "type": "string"
        },
        "source_path": {
          "alias": null,
          "default": null,
          "has_default": false,
          "required": true,
          "type": "string"
        }
      },
      "required": [
        "source_path"
      ]
    },
    "mutate_curation_spec": {
      "params": {
        "dry_run": {
          "alias": null,
          "default": true,
          "has_default": true,
          "required": false,
          "type": "boolean"
        },
        "op": {
          "alias": null,
          "default": null,
          "has_default": false,
          "required": true,
          "type": "string"
        },
        "params_json": {
          "alias": null,
          "default": null,
          "has_default": false,
          "required": true,
          "type": "string"
        },
        "quality": {
          "alias": null,
          "default": null,
          "has_default": true,
          "required": false,
          "type": "string | null"
        },
        "source_path": {
          "alias": null,
          "default": null,
          "has_default": true,
          "required": false,
          "type": "string | null"
        },
        "spec_path": {
          "alias": null,
          "default": null,
          "has_default": false,
          "required": true,
          "type": "string"
        },
        "view_id": {
          "alias": null,
          "default": null,
          "has_default": false,
          "required": true,
          "type": "string"
        }
      },
      "required": [
        "op",
        "params_json",
        "spec_path",
        "view_id"
      ]
    }
  },
  "models": {
    "CurationMutationRequest": {
      "fields": {
        "dry_run": {
          "alias": null,
          "default": true,
          "has_default": true,
          "required": false,
          "type": "boolean"
        },
        "op": {
          "alias": null,
          "default": null,
          "has_default": false,
          "required": true,
          "type": "string"
        },
        "params_json": {
          "alias": null,
          "default": null,
          "has_default": false,
          "required": true,
          "type": "string"
        },
        "quality": {
          "alias": null,
          "default": null,
          "has_default": true,
          "required": false,
          "type": "QualityProfile | string | null"
        },
        "source_path": {
          "alias": null,
          "default": null,
          "has_default": true,
          "required": false,
          "type": "string | null"
        },
        "spec_path": {
          "alias": null,
          "default": null,
          "has_default": false,
          "required": true,
          "type": "string"
        },
        "view_id": {
          "alias": null,
          "default": null,
          "has_default": false,
          "required": true,
          "type": "string"
        }
      }
    },
    "CurationSpecV1": {
      "fields": {
        "global_abstractions": {
          "alias": null,
          "default": [],
          "has_default": true,
          "required": false,
          "type": "array[any]"
        },
        "metadata": {
          "alias": null,
          "default": {},
          "has_default": true,
          "required": false,
          "type": "object"
        },
        "schema_version": {
          "alias": null,
          "default": "1.0",
          "has_default": true,
          "required": false,
          "type": "literal['1.0']"
        },
        "views": {
          "alias": null,
          "default": [],
          "has_default": true,
          "required": false,
          "type": "array[DiagramViewSpec]"
        }
      }
    },
    "LayoutDiagnosticReceipt": {
      "fields": {
        "code": {
          "alias": null,
          "default": null,
          "has_default": false,
          "required": true,
          "type": "string"
        },
        "evidence": {
          "alias": null,
          "default": {},
          "has_default": true,
          "required": false,
          "type": "object"
        },
        "gate_id": {
          "alias": null,
          "default": null,
          "has_default": false,
          "required": true,
          "type": "GateId"
        },
        "message": {
          "alias": null,
          "default": null,
          "has_default": false,
          "required": true,
          "type": "string"
        },
        "repair_hint": {
          "alias": null,
          "default": null,
          "has_default": false,
          "required": true,
          "type": "string"
        },
        "severity": {
          "alias": null,
          "default": null,
          "has_default": false,
          "required": true,
          "type": "DiagnosticSeverity"
        },
        "subject": {
          "alias": null,
          "default": null,
          "has_default": false,
          "required": true,
          "type": "DiagnosticSubject"
        },
        "supported_fixes": {
          "alias": "supportedFixes",
          "default": [],
          "has_default": true,
          "required": false,
          "type": "array[SupportedFixAction]"
        }
      }
    },
    "LintDiagnostic": {
      "fields": {
        "code": {
          "alias": null,
          "default": null,
          "has_default": false,
          "required": true,
          "type": "string"
        },
        "evidence": {
          "alias": null,
          "default": {},
          "has_default": true,
          "required": false,
          "type": "object"
        },
        "gate": {
          "alias": null,
          "default": null,
          "has_default": false,
          "required": true,
          "type": "GateId"
        },
        "message": {
          "alias": null,
          "default": null,
          "has_default": false,
          "required": true,
          "type": "string"
        },
        "offending_symbols": {
          "alias": null,
          "default": [],
          "has_default": true,
          "required": false,
          "type": "array[string]"
        },
        "repair_hint": {
          "alias": null,
          "default": null,
          "has_default": false,
          "required": true,
          "type": "string"
        },
        "rule_id": {
          "alias": null,
          "default": null,
          "has_default": true,
          "required": false,
          "type": "string | null"
        },
        "severity": {
          "alias": null,
          "default": null,
          "has_default": false,
          "required": true,
          "type": "DiagnosticSeverity"
        },
        "subject": {
          "alias": null,
          "default": null,
          "has_default": true,
          "required": false,
          "type": "DiagnosticSubject | null"
        },
        "supported_fixes": {
          "alias": null,
          "default": [],
          "has_default": true,
          "required": false,
          "type": "array[SupportedFixAction]"
        },
        "view_id": {
          "alias": null,
          "default": null,
          "has_default": true,
          "required": false,
          "type": "string | null"
        },
        "witness_path": {
          "alias": null,
          "default": [],
          "has_default": true,
          "required": false,
          "type": "array[string]"
        }
      }
    },
    "ProjectRequest": {
      "fields": {
        "depth": {
          "alias": null,
          "default": 2,
          "has_default": true,
          "required": false,
          "type": "integer"
        },
        "include_edge_rollups": {
          "alias": null,
          "default": true,
          "has_default": true,
          "required": false,
          "type": "boolean"
        },
        "max_nodes": {
          "alias": null,
          "default": 12,
          "has_default": true,
          "required": false,
          "type": "integer"
        },
        "quality": {
          "alias": null,
          "default": null,
          "has_default": true,
          "required": false,
          "type": "QualityProfile | null"
        },
        "scope": {
          "alias": null,
          "default": null,
          "has_default": true,
          "required": false,
          "type": "string | null"
        },
        "session_id": {
          "alias": null,
          "default": "default",
          "has_default": true,
          "required": false,
          "type": "string"
        },
        "source_path": {
          "alias": null,
          "default": null,
          "has_default": false,
          "required": true,
          "type": "string"
        }
      }
    }
  }
}
```
<!-- archigram-schema-contract:end -->
