# Runbook: CPU saturation (ServiceCpuSaturated)

## Symptoms
ServiceCpuSaturated fires when a service uses more than 0.4 of its 0.5 CPU core limit for 30 seconds. Requests to it may get slower; the service usually stays up.

## Likely causes
- A background job stuck in a loop, for example inventory's search index rebuild.
- A traffic spike: many more requests than usual.
- Inefficient code shipped in a recent release.

## How to check
- Is traffic higher than usual? If requests per second are normal, customer requests are not what is using the CPU.
- Look for a background job that started just before the CPU climbed ("background job started" in the logs).
- Check recent changes.

## Fix
- A runaway background job: restart the service. That stops the job; it runs again on its normal schedule.
- A traffic spike: don't restart during a spike, because it drops requests. Add capacity or wait for the spike to pass.
