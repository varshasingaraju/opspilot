# Runbook: timeouts and slow dependencies

## Symptoms
Errors like "TimeoutError calling <service> (limit N ms)" in the caller's logs, 504 responses, or the CheckoutLatencyHigh alarm.

## Two very different causes
A timeout error only means the caller stopped waiting. That happens for one of two reasons:
1. The dependency really is slow: its own response time has gone up.
2. The caller's timeout is too short: the dependency is as fast as usual, but the limit is below its normal response time.
Always compare the dependency's own response time with the caller's timeout setting before acting. The fixes are opposite.

## How to check
- The dependency's own 95th-percentile response time.
- The caller's timeout setting, and when it last changed.
- How long the caller waits for the dependency, and how many of its calls time out.

## Fixes
- Timeout too short after a recent change: roll the setting back to its previous value.
- One of our own services is slow: look for CPU saturation, memory pressure or a stuck background job. Restarting the slow service usually clears it.
- The external bank is slow: we cannot fix the bank. Do not restart payments, and do not raise BANK_TIMEOUT_MS far above normal: customers would wait longer and requests would pile up. Escalate to a human and to the provider; errors stop when the provider recovers.

## Normal values
- bank answers in 50–120 ms; BANK_TIMEOUT_MS defaults to 2000.
- inventory answers in under 50 ms.
- A checkout normally completes in under half a second.
