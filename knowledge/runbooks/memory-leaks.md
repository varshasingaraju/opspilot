# Runbook: memory leaks and out-of-memory kills

## Symptoms
A service's memory keeps growing for minutes without coming back down. When it reaches the 256 MB limit, Docker kills it: the service disappears (ServiceDown) with exit code 137 and OOMKilled true.

## How to confirm
- The service's memory history climbs steadily instead of staying flat.
- The container state shows it was killed for using too much memory.
- A lack of error logs before the kill is normal: the process is killed without warning, so it cannot log anything.

## Fix
Restart the service. That frees the memory and restores the service quickly, but a real leak will come back, so record it in the postmortem as needing a code fix.

## Follow-up
Find what started the leak, such as a recent release or feature flag. Watch memory after the restart: if it climbs again at the same speed, escalate to the team that owns the service.
