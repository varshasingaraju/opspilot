# Runbook: inventory database errors

## Symptoms
inventory returns 500 errors with messages like "sqlite3.OperationalError: database is locked". Services that call it (gateway, orders) show "inventory returned 500".

## Background
Inventory keeps stock levels in a SQLite database file. "database is locked" means a write could not get the lock in time, usually because a stuck connection or transaction is holding it.

## Fix
Restart inventory. This closes every connection and releases the lock. Stock data is stored on disk and survives the restart.

## If it comes back
Look for background jobs or unusual traffic writing to the database, and escalate if the errors return within minutes.
