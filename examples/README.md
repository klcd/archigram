# ArchiGram examples

The pages under `docs/examples/` are generated from what is in this directory.

| Example | Input | Spec | Page |
| --- | --- | --- | --- |
| Guided tour: checkout service | [`checkout/src/checkout`](checkout/src/checkout) (nine small modules written for the docs) | [`checkout/archigram/`](checkout/archigram) | `docs/examples/checkout.html` |
| Field test: click | the installed `click` package (version pinned by `uv.lock`) | [`external/click/views.yaml`](external/click/views.yaml) | `docs/examples/external.html` |
| Field test: Starlette | the installed `starlette` package (version pinned by `uv.lock`) | [`external/starlette/views.yaml`](external/starlette/views.yaml) | `docs/examples/external.html` |
| Recipes: bring your own generator | native-tool outputs checked in under [`recipes/`](recipes/README.md) (dependency-cruiser, cargo-modules, godepgraph, SCIP, jdeps, pydeps, terraform, bazel) | `recipes/<recipe>/views.yaml` | `docs/examples/recipes.html` (static; recipes replayed by `tests/fuzz/fuzz_generator_adapters.py`) |

The self-hosted docs example (ArchiGram on its own source) lives in `docs/architecture/`.

## Regenerate the website data

```bash
uv run python examples/build_site_data.py
```

This runs the `archigram` CLI and the MCP tool functions on every example and
writes `docs/examples/data/*.js` and `docs/examples/generated/**`. Nothing on
the example pages is typed by hand except the prose.
