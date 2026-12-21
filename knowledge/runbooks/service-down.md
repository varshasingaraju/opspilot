# Runbook: a service is down (ServiceDown)

## Symptoms
The ServiceDown alarm: Prometheus cannot reach a service. Services that call it log "ConnectionError calling <service>" and return 503.

## Find out why it stopped
Check the container's state and exit code:
- Exit code 1 (or another small number): the application crashed. Read its last log lines before it stopped; look for CRITICAL or "Fatal".
- Exit code 137 with OOMKilled true: Docker killed it for using more than its memory limit. See the memory leaks runbook.
- Exit code 137 without OOMKilled: something stopped it forcefully, for example a manual kill.
- Exit code 0: it was shut down on purpose.

## Fix
Restart the service. Services are not restarted automatically, so a stopped service stays down until someone restarts it. Afterwards, confirm it is reachable again and that the gateway's error rate returns to normal within a few minutes.

## If it keeps crashing
If the service crashes again soon after a restart, stop restarting it. A crash loop means the cause is still there, often a bad setting or a bad release. Check recent changes and escalate to a human.
