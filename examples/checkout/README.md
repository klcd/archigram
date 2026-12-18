# Guided tour: checkout service

A deliberately small service used to explain what ArchiGram extracts and what
an agent may and may not change in a diagram.

Module imports (exactly the 10 import edges the extractor reports):

```text
checkout_api    -> auth_guard
auth_guard      -> order_service
order_service   -> order_repo, payment_service, retry_helper, log_util
order_repo      -> postgres_driver
retry_helper    -> payment_service
payment_service -> stripe_client, log_util
```

## Try it

```bash
# Lint the committed view (passes all five gates)
uv run archigram lint examples/checkout/src/checkout --spec examples/checkout/archigram/views.yaml

# Each file in archigram/refused/ is an edit the gates reject
uv run archigram lint examples/checkout/src/checkout --spec examples/checkout/archigram/refused/2_hide_auth.yaml

# Compile the diagram
uv run archigram apply examples/checkout/src/checkout \
  --spec examples/checkout/archigram/views.yaml --out-dir /tmp/checkout-diagrams
```

| Spec | Result |
| --- | --- |
| `archigram/raw.yaml` | Everything extracted, no rules (19 nodes, 13 edges) |
| `archigram/views.yaml` | Accepted: hide logging, skip the retry wrapper, group persistence |
| `archigram/refused/1_invent_component.yaml` | Gate 1: names a module that does not exist |
| `archigram/refused/2_hide_auth.yaml` | Gate 2: hides a protected, mid-chain node |
| `archigram/refused/3_drop_payment_provider.yaml` | Gates 2 + 3: cuts the required path to `stripe_client` |
| `archigram/refused/4_group_unrelated.yaml` | Gate 3: grouping would create a cycle (the CLI currently misreports this; the MCP tool reports `INDUCED_PARTITION_CYCLE`) |
| `archigram/refused/5_over_budget.yaml` | Gate 4: more boxes than the human allows |
