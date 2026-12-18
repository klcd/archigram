# Structural Graph Digest: `checkout`

## 1. Topology Overview
- **Nodes**: 19 | **Edges**: 13
- **Weakly Connected Components**: 8 | **Strongly Connected Components**: 19

## 2. Package & Containment Hierarchy
- `checkout` (9 nodes): `checkout.auth_guard`, `checkout.checkout_api`, `checkout.log_util`, `checkout.order_repo`
- `<root>` (1 nodes): `checkout`
- `checkout.auth_guard` (1 nodes): `checkout.auth_guard.AuthGuard`
- `checkout.checkout_api` (1 nodes): `checkout.checkout_api.handle_checkout`
- `checkout.log_util` (1 nodes): `checkout.log_util.log_event`
- `checkout.order_repo` (1 nodes): `checkout.order_repo.OrderRepo`

## 3. Top PageRank & Centrality Hubs
- `checkout.payment_service` (module, PR=0.0942, BW=0.0163, in=2, out=2)
- `checkout.log_util` (module, PR=0.0910, BW=0.0000, in=2, out=0)
- `checkout.order_service` (module, PR=0.0847, BW=0.0392, in=1, out=4)
- `checkout.postgres_driver` (module, PR=0.0762, BW=0.0000, in=1, out=0)
- `checkout.log_util.log_event` (function, PR=0.0749, BW=0.0000, in=2, out=0)
- `checkout.stripe_client` (module, PR=0.0730, BW=0.0000, in=1, out=0)

## 4. Cohesive Communities & SemRef Coupling
- `cluster_0` (nodes=5, intra_w=6.00, inter_w=2.00, cohesion=0.75): `checkout.log_util`, `checkout.order_service`, `checkout.payment_service`, `checkout.retry_helper`, `checkout.stripe_client`
- `cluster_1` (nodes=2, intra_w=1.00, inter_w=1.00, cohesion=0.50): `checkout.auth_guard`, `checkout.checkout_api`
- `cluster_2` (nodes=2, intra_w=1.00, inter_w=1.00, cohesion=0.50): `checkout.log_util.log_event`, `checkout.payment_service.PaymentService`
- `cluster_3` (nodes=2, intra_w=1.00, inter_w=1.00, cohesion=0.50): `checkout.order_repo`, `checkout.postgres_driver`
- `cluster_4` (nodes=2, intra_w=1.00, inter_w=1.00, cohesion=0.50): `checkout.order_service.OrderService`, `checkout.retry_helper.pay_with_retry`
- `cluster_5` (nodes=1, intra_w=0.00, inter_w=0.00, cohesion=1.00): `checkout`

### Inter-Community Coupling
- `cluster_0` -> `cluster_3`: edges=1, weight=1.00
- `cluster_1` -> `cluster_0`: edges=1, weight=1.00
- `cluster_4` -> `cluster_2`: edges=1, weight=1.00

## 5. Candidate Leaf Sinks (`prune_leaves`)
- `checkout.log_util` (module, in=2, out=0)
- `checkout.log_util.log_event` (function, in=2, out=0)
- `checkout.postgres_driver` (module, in=1, out=0)
- `checkout.retry_helper.pay_with_retry` (function, in=1, out=0)
- `checkout.stripe_client` (module, in=1, out=0)
- `checkout` (package, in=0, out=0)

## 6. Candidate Wrapper / Plumbing Chains (`bypass_vertices`)
- `checkout.auth_guard` (module, in=1, out=1, product=1)
- `checkout.order_repo` (module, in=1, out=1, product=1)
- `checkout.retry_helper` (module, in=1, out=1, product=1)
- `checkout.payment_service` (module, in=2, out=2, product=4)
- `checkout.order_service` (module, in=1, out=4, product=4)