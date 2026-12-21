# Retrieval results (18 questions, 2026-12-21 23:38)

| Method | hit@1 | hit@3 | MRR | ms per search |
|---|---|---|---|---|
| keyword | 72% | 94% | 0.83 | 4 |
| meaning | 83% | 94% | 0.89 | 19 |
| hybrid | 78% | 94% | 0.85 | 18 |
| hybrid+rerank | 83% | 94% | 0.88 | 750 |

Questions where hybrid+rerank did not put a right document first:

- 'payments timing out when calling the bank': wanted timeouts-and-slow-dependencies; first right result at rank 3
- "PricingError: no discount rule for product 'mug'": wanted config-changes-and-feature-flags; first right result at rank not in top 5
- 'a background job started and the service got slow': wanted cpu-saturation; first right result at rank 2
