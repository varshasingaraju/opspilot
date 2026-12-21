# Runbook: checkout failures (CheckoutErrorRateHigh)

## When this applies
The CheckoutErrorRateHigh alarm fires when more than 5% of customer requests at the gateway fail with a 5xx status for 20 seconds. Customers cannot buy, so this is always urgent.

## First five minutes
1. Measure how bad it is: the error percent, and which endpoints fail (/checkout, /products or both).
2. Find where the errors start. The gateway only reports the symptom. Each service logs the error it received from the next one, for example "orders returned 502: payments returned 504: ...". The deepest service in that chain is usually where the cause is.
3. Ask what changed: settings changes, feature flags and restarts in the last 30 minutes. Most incidents start right after a change.
4. Check that every service is running.

## Reading the error chain
- A 502 from a service means the service behind it answered with an error. Look inside that service.
- A 503 means the service behind could not be reached. It is probably down: check the container state.
- A 504 means the service behind was too slow for the caller's timeout. Either it really is slow, or the timeout is too short.

## Common causes
- A bad settings change or feature flag (see the config changes and feature flags runbook)
- A service that crashed or was killed (see the service down runbook)
- A slow dependency or a timeout set too low (see the timeouts runbook)
- Database errors in inventory (see the inventory database runbook)

## Things not to do
- Don't restart the gateway to fix errors from services behind it. It only passes them on.
- Don't change several things at once. You won't know which change helped.
