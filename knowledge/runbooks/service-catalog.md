# ShopLite service catalog

## Overview
ShopLite is an online shop made of five services that call each other over HTTP. Customers only talk to the gateway. A checkout flows gateway → orders → inventory (reserve the stock) → payments → bank (charge the customer). If charging fails, orders gives the reserved stock back to inventory.

## gateway
The front door for all customer traffic. GET /products asks inventory; POST /checkout asks orders. The gateway does no work of its own, so errors it returns almost always come from a service behind it.
Settings: INVENTORY_TIMEOUT_MS (default 3000), ORDERS_TIMEOUT_MS (default 8000).

## orders
Creates orders: reserves stock in inventory, works out the price, charges the customer through payments, and stores the order in its SQLite database.
Settings: INVENTORY_TIMEOUT_MS (default 3000), PAYMENTS_TIMEOUT_MS (default 3000), NEW_PRICING_ENGINE (feature flag, default false).
Depends on: inventory, payments.

## payments
Charges customers by calling the external bank.
Settings: BANK_TIMEOUT_MS (default 2000) — how long payments waits for the bank before giving up.
Depends on: bank.

## inventory
The product catalog, prices and stock levels, stored in SQLite. Also runs a background job that rebuilds the product search index.
Depends on: nothing.

## bank
An external payment provider, outside our control. It normally answers in 50–120 ms. We cannot restart it or change its settings. If it is slow or down, the options are to wait, or to change how payments handles it.

## Resource limits
Every service may use at most 0.5 CPU cores and 256 MB of memory. A service that goes over its memory limit is killed by Docker (exit code 137, OOMKilled). Services are not restarted automatically: a service that stops stays down until someone restarts it.

## Alarms
- CheckoutErrorRateHigh: more than 5% of customer requests at the gateway fail with a 5xx status for 20 seconds.
- CheckoutLatencyHigh: the slowest 5% of customer requests take more than 1 second for 20 seconds.
- ServiceDown: Prometheus cannot reach a service for 15 seconds.
- ServiceCpuSaturated: a service uses more than 0.4 of its 0.5 CPU cores for 30 seconds.

## HTTP status codes between services
- 502: the service behind answered with an error. Look inside that service.
- 503: the service behind could not be reached (connection refused). It is probably down.
- 504: the service behind did not answer in time (timeout).
- 409: out of stock. A normal business outcome, not an incident.
