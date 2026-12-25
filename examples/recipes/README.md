# Recipes: native generator → ArchiGram → 5 Gates

ArchiGram does not re-implement language analyzers. Each language already has a tool that
resolves imports the way its compiler does: dependency-cruiser for TS/JS, cargo-modules for
Rust, godepgraph or scip-go for Go, jdeps or scip-java for the JVM, pydeps for Python,
`terraform graph` and `bazel query` for infrastructure. ArchiGram reads their output into one
Canonical IR, applies your curation as checked rules, and refuses to write a diagram that fails
any of the five gates.

Every recipe below has the same three steps:

1. **Run the native tool** (you run this in your own project; the output is checked in here).
2. **`archigram apply --from <tool>`** with a small `views.yaml` contract and either inline
   flags or rules in the spec.
3. **Read the gate result.** `apply` writes the diagram only when all five gates pass; add
   `--check` in CI to fail on drift.

Run `uv run archigram adapters` to list every supported `--from` tool, the native command that
produces its input, and the `--format` / `--dot-profile` it stands for. `--from` is only an
alias: `--from jdeps` and `--format dot --dot-profile jdeps` load identical IR.

| Recipe | Ecosystem | `--from` | Native input | Curation shown |
| --- | --- | --- | --- | --- |
| [`ts-depcruise`](ts-depcruise) | TS/JS | `depcruise` | `deps.json` | `--exclude` tests, inline `--prune` |
| [`rust-cargo-modules`](rust-cargo-modules) | Rust | `cargo-modules` | `modules.dot` | spec `collapse_partition` + `prune_leaves` |
| [`go-godepgraph`](go-godepgraph) | Go | `godepgraph` | `godeps.dot` | inline `--prune`, `--group` stdlib |
| [`scip-go`](scip-go) | Go (any SCIP indexer) | `scip-go` | `index.scip.json` | `--exclude` fakes, spec `collapse_partition` |
| [`java-jdeps`](java-jdeps) | Java/JVM | `jdeps` | `app.jar.dot` | spec `collapse_partition` JDK + `bypass_vertices` |
| [`python-pydeps`](python-pydeps) | Python | `pydeps` | `pydeps.dot` | inline `--prune` |
| [`infra-terraform`](infra-terraform) | Terraform | `terraform` | `tf.dot` | spec `collapse_partition` of a module |
| [`infra-bazel`](infra-bazel) | Bazel | `bazel` | `bazel.dot` | inline `--prune`, `--group` external repo |

The inputs are small, hand-checked samples of each tool's real output format. They are also
the seeds of `tests/fuzz/fuzz_generator_adapters.py`, which replays every recipe from
[`recipes.yaml`](recipes.yaml) with `archigram apply --check`, so the commands below cannot
silently rot. All commands run from the repository root.

## Two ways to leave things out

| | `--exclude` (corpus scope) | `--prune` / `--bypass` / `--group` (curation) |
| --- | --- | --- |
| When it acts | Before the IR is built | After the IR is built, as `CurationSpecV1` rules |
| What it means | "This file is not part of the system I am describing" | "This is part of the system, but not of this view" |
| Matches | File paths (`tests/**`, `*_fake.go`, `node_modules`) | Node ids (`shop.audit`, `npm:*`, `module.network.*`) |
| Checked by the gates | No: excluded facts never exist, so nothing can protect them | Yes: grounding, protected nodes, reachability, budgets, syntax |
| Typical use | Tests, generated code, vendored copies | Hiding leaves, skipping layers, grouping packages |

Use `--exclude` only for files that are genuinely outside the system. Everything else should be
a rule, because a rule is checked: Gate 1 fails a glob that matches nothing, Gate 2 fails a rule
that hides a protected node, and Gate 3 fails a rule that cuts a required path or introduces a
cycle. A pre-IR filter cannot be checked that way, because the facts it removed are gone before
any gate runs. And asking a language model to "leave out the tests and group the stdlib" gives
you a diagram nobody can verify; ArchiGram compiles the same intent into rules and checks them.

Inline flags are sugar for the same rules. Add `--emit-spec effective.yaml` to any `apply` or
`lint` call to see the exact rules they compiled to, or use
`archigram curate inline views.yaml --prune ... --input <file>` to write them into the spec
after a full five-gate run.

---

## TS/JS: dependency-cruiser

```bash
# 1. In your project (dependency-cruiser resolves tsconfig paths, barrels and workspaces):
npx depcruise src --ts-config tsconfig.json --output-type json > deps.json

# 2. ArchiGram: tests are out of scope; types, the test runner and Node built-ins are hidden.
uv run archigram apply examples/recipes/ts-depcruise/deps.json --from depcruise \
  --spec examples/recipes/ts-depcruise/views.yaml \
  --out-dir examples/recipes/ts-depcruise/diagrams \
  --exclude '**/*.test.ts' \
  --prune src/types.ts --prune npm:vitest --prune 'core:*'
```

`views.yaml` holds only the contract: `src/api/routes.ts` and `src/repo/db.ts` stay visible and
routes must still import its way to the database layer. Local modules keep their repo-relative
path as id; npm packages become `npm:<package>` and Node built-ins `core:<name>`.

Note what `--exclude` did not remove: `npm:vitest` is only imported by the excluded test file,
but it is a package, not a file, so it stays in the IR until the `--prune` rule hides it (and
Gate 1 would fail that rule if vitest ever disappeared from `deps.json`).

## Rust: cargo-modules

```bash
# 1. In your crate:
cargo modules dependencies --lib --no-externs --no-fns > modules.dot

# 2. ArchiGram: the curation is in the spec (reviewed like code).
uv run archigram apply examples/recipes/rust-cargo-modules/modules.dot --from cargo-modules \
  --spec examples/recipes/rust-cargo-modules/views.yaml \
  --out-dir examples/recipes/rust-cargo-modules/diagrams
```

The `cargo-modules` profile turns `owns` edges into parent/child nesting and `uses` edges into
`imports`, and maps `crate::mod::Item` paths to dotted ids (`shop.repo.Store`). The spec folds
`shop.repo` into one Storage box and prunes the `shop.util` helper; Gate 3 checks that
`Router` still reaches `OrderService`. For crate-level graphs use `--from cargo-depgraph`
(`cargo depgraph > crates.dot`); for symbol-level graphs use rust-analyzer's SCIP output.

## Go: godepgraph

```bash
# 1. In your module:
godepgraph -s github.com/acme/shop/cmd/shop > godeps.dot

# 2. ArchiGram: hide the mocks package, fold the standard library into one box.
uv run archigram apply examples/recipes/go-godepgraph/godeps.dot --from godepgraph \
  --spec examples/recipes/go-godepgraph/views.yaml \
  --out-dir examples/recipes/go-godepgraph/diagrams \
  --prune github.com/acme/shop/internal/mocks \
  --group stdlib=net/http --group stdlib=os --group stdlib=database/sql
```

The contract requires `cmd/shop` to reach `internal/store` through imports. For call graphs
use `--from go-callvis`; for symbol-level graphs use SCIP (next recipe).

## SCIP indexers (scip-go, scip-typescript, scip-java, rust-analyzer, scip-python, ...)

```bash
# 1. Any SCIP indexer, then export the index as JSON with the `scip` CLI:
scip-go && scip print --json index.scip > index.scip.json
#   (or: npx @sourcegraph/scip-typescript index | scip-java index | rust-analyzer scip . |
#        scip-python index . --project-name mypkg | scip-clang ... | scip-dotnet index)

# 2. ArchiGram: test fakes are out of scope; the store package becomes one box.
uv run archigram apply examples/recipes/scip-go/index.scip.json --from scip-go \
  --spec examples/recipes/scip-go/views.yaml \
  --out-dir examples/recipes/scip-go/diagrams \
  --exclude '**/*_fake.go'
```

SCIP gives symbol-level `calls` edges (a reference inside a definition's `enclosingRange`), so
the contract here is a call path: `Handle()` must still reach `Log()`. Node ids are full SCIP
symbols, so globs match on the package part, e.g. ``"*`github.com/acme/shop/internal/store`/*"``.
Both protojson camelCase (`scip print --json`) and snake_case exports are accepted. Every SCIP
indexer is listed in `archigram adapters`; they all map to `--format scip`.

## Java: jdeps

```bash
# 1. On your built jar:
jdeps -verbose:package -dotoutput jdeps-out build/libs/app.jar   # writes jdeps-out/app.jar.dot

# 2. ArchiGram: fold the JDK into one box and skip the service layer.
uv run archigram apply examples/recipes/java-jdeps/app.jar.dot --from jdeps \
  --spec examples/recipes/java-jdeps/views.yaml \
  --out-dir examples/recipes/java-jdeps/diagrams
```

The `jdeps` profile nests packages under their archive (`app.jar/com.acme.shop.api`) and marks
JDK modules external. The spec's `bypass_vertices` splices `com.acme.shop.service` out, and Gate 3
proves `api` still reaches `repo` through the spliced edges. For symbol-level views use
`scip-java index`.

## Python: pydeps (or the built-in AST reader)

```bash
# 1. In your project:
pydeps shop --show-dot --no-output --max-bacon 2 > pydeps.dot

# 2. ArchiGram:
uv run archigram apply examples/recipes/python-pydeps/pydeps.dot --from pydeps \
  --spec examples/recipes/python-pydeps/views.yaml \
  --out-dir examples/recipes/python-pydeps/diagrams \
  --prune shop.audit
```

Python needs no external tool: `archigram apply examples/python-quickstart/shop --from python`
reads the same `shop` package with the standard-library `ast` module and produces the same
module ids (plus classes, functions and calls). pydeps is useful when you already have its
output or want its `--max-bacon` / `--cluster` behaviour.

## Infrastructure: terraform graph

```bash
# 1. In your Terraform root module:
terraform graph > tf.dot

# 2. ArchiGram:
uv run archigram apply examples/recipes/infra-terraform/tf.dot --from terraform \
  --spec examples/recipes/infra-terraform/views.yaml \
  --out-dir examples/recipes/infra-terraform/diagrams
```

The `terraform` profile strips `[root]` and `(expand)` decorations, drops the `root`,
`meta.count-boundary` and `(close)` bookkeeping nodes, and nests resources under their module.
The spec folds `module.network` into one box.

## Infrastructure: bazel query

```bash
# 1. In your workspace:
bazel query 'deps(//app/server)' --output graph --nograph:factored > bazel.dot

# 2. ArchiGram: hide test utilities, fold the Maven repository into one box.
uv run archigram apply examples/recipes/infra-bazel/bazel.dot --from bazel \
  --spec examples/recipes/infra-bazel/views.yaml \
  --out-dir examples/recipes/infra-bazel/diagrams \
  --prune app/handlers:handlers_test_utils --group 'maven=@maven*'
```

Labels become `package:target` ids nested under their package (`lib/storage:storage`), and
external repositories become `@repo:target`. CMake works the same way:
`cmake -B build --graphviz=build/targets.dot`, then `--from cmake`.

## In CI

Commit the diagrams and add `--check` to the same command. `apply --check` regenerates in
memory, runs all five gates, and fails if a committed file differs, with zero model calls. See
[`examples/ci/`](../ci) for GitHub and GitLab templates.
