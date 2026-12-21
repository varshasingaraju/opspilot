# Runbook: bad settings changes and feature flags

## How settings work in ShopLite
Every service has settings, like timeouts and feature flags, that can be changed without redeploying. Every change is recorded with the time, the old and new value, who changed it and why. A feature flag is a setting that switches new code on or off, for example orders' NEW_PRICING_ENGINE.

## Symptoms of a bad change
Errors or slowness that begin within a few minutes after a change, in the service that was changed or in services that call it. New error types that were never seen before are a strong sign that new code was switched on.

## How to check
1. List the changes from the last hour.
2. Compare the time of each change with the time the errors started.
3. Check whether the errors come from the changed service.

## Fix: roll back
Set the setting back to its previous value (the old value is in the change history). For a feature flag, switch it off. Rolling back is fast and safe, and it is usually the right first move even before the bug is fully understood.
Restarting the service does NOT help: settings are stored on disk and survive restarts, so the bad value comes straight back.

## After rolling back
Confirm that errors drop within a few minutes. Tell the person who made the change, and keep the flag off until the code is fixed.
