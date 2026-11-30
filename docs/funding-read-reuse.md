# Funding and background account read reuse

The change reduces duplicate requests without lowering funding RPS or worker
concurrency. It does not promise that the provider's total quota is sufficient.

## Funding reads

Each FundingRpc instance coalesces simultaneous identical supported reads.
The key includes the method and all parameters, including commitment,
pagination, encoding, transaction version and minContextSlot. Provider routing
and cooldown remain unchanged. Distinct readers/providers do not share results.

Validated confirmed/finalized getTransaction results may be reused for 10 seconds
across jobs within that reader. The cache has a maximum of 64 entries and 4 MiB
of serialized receipt data. Confirmed results cannot satisfy finalized requests;
processed results are not retained. Callers receive separate copies. History
pages, account reads, null/unavailable results and exceptions are not retained
after their in-flight readers finish. Admission verdicts are never cached here.

Cancellation of one waiter does not cancel another waiter's shared request.
When the last waiter leaves, unfinished work is cancelled and cleaned up.

## Account warmups

Identical background warmups share their pending result only within the same
cache generation, subscription versions, account order and request options.
The flight registry is bounded to 64 entries. Foreground builds and cache-only
buys never join a background request. After yielding to trading priority, reads
check the cache again so a concurrent HTTP or WebSocket fill can avoid a read.

A shared-account repair defers to a pending warmup only when the warmup started
with the current acknowledged subscription. A pre-ACK warmup cannot replace the
post-ACK baseline. Failed warmups release their coverage so recovery can retry.
Fork/slot/TTL checks, null-account handling and recovery backoff are preserved.

## Measurement

The normal health log now includes `funding_read_reuse` per reader:

- `joined`: callers sharing an identical pending read.
- `receipt_hits`: reads satisfied by the bounded transaction cache.
- `started`: new coalesced read tasks (not provider attempts).

`cache_reads` adds `warm_joined` (background calls joined) and `post_wait_hits`
(account misses filled while waiting). Existing warm/repair batch counters count
actual logical HTTP batches. These are cumulative counters; compare deltas over
the same interval along with completed jobs, oldest pending age and 429 logs.
An avoided logical call can save zero or several provider attempts depending on
cooldown/fallback. Do not equate these metrics directly with billed CU.

Deterministic tests cover two identical concurrent queries becoming one provider
request, separate result copies, cache expiry/commitment separation, failure and
cancellation cleanup, two warmups sharing one HTTP request, a WebSocket fill
avoiding HTTP entirely, pre-ACK repair requirements and recovery after failure.

Validation: the selected Python suites passed 221 tests with one unrelated
`test_child_budget_atomic_across_connections_and_persistent` SQLite lock failure;
the same failure reproduced after loading the HEAD versions of the changed
Python runtime modules. The SDK cache/recovery suites passed 50 tests. No VPS
deployment or production quota/latency claim is implied by these results.

## Optional separate history provider

NodeReal's API overview lists a Solana Open Platform endpoint:
https://docs.nodereal.io/reference/getting-started-with-your-api

This establishes documented availability, not access or throughput for the
user's account. No NodeReal credentials were loaded or probed in this change.
Before routing production history there, verify mainnet genesis, bounded
getSignaturesForAddress pages (including minContextSlot/before/until),
getTransaction with the application's encoding/version requirements, historical
coverage, rate-limit semantics and latency on the VPS. A dedicated history lane
needs explicit routing/configuration: merely adding a third execution fallback
does not remove history traffic from Alchemy. Do not use a public demo key as a
production capacity substitute or bypass provider cooldown.
