# Runbook: false alarms and problems that fix themselves

## Check the alarm is still true
Alarms look at the last minute of data, so they can keep firing for a short time after a problem has ended. Check the current numbers first: if the error rate is already back to normal, there may be nothing to fix.

## Short spikes
A single short burst of errors lasting under a minute, with no recent changes and every service running, is usually not worth an action. Record it and keep watching.

## When doing nothing is right
- The error rate is back to normal and still falling.
- No service is down and nothing changed recently.
- The cause is an external provider that is already recovering.
Doing nothing is a valid decision. Every action, including a restart, carries its own risk.
