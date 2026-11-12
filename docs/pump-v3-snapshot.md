# Pump create / V3 snapshot compatibility

The fast path accepts successful Pump `Create`/`CreateV2` transactions containing
`BuyV3`, `BuyExactQuoteInV3`, `SellV3`, and `ExtendAccount` of the same curve.
It preserves program-attributed event order and verifies the extension instruction
accounts/discriminator. Unknown actions require cached account data for buys;
missing data skips the buy under the cache-only policy below.

`pump-create-events.cjs` bounds the event layout, including CreateEvent depth and
TradeEvent creator_fee_unclaimed. Every buy/sell must reconcile token and quote
changes against the preceding event. SOL aliases must agree with quote fields.
Reserves are the final event's virtual/real reserves, not the account's gross
lamports/token balance: retained protocol/creator fees and rent are excluded.
The projected 125-byte curve is a quote-only view for the existing builder; it is
not a full modern account and never enters the shared account cache.

The real fixture (create signature `4GWEjSyJUoKMhhHRX1QbxhFH3cjrxnBwHD6px1iFdvNs3C1pAhMr5LXMyRX9nDHHF1pJprR2Df76esohUn1pKpJD`,
slot 465949034) has another eight zero bytes after the published TradeEvent fields.
Those bytes remain opaque. This exact shape is accepted only with receipt balance
corroboration: final base vault tokens and quote balance must equal the projected
reserves plus known unsold inventory / retained fees. For SOL, independently
identified creation/extension rent is subtracted. Missing proof, nonzero/other
unknown tails or inconsistent balances disable projection. Compiled System
CreateAccount from processed gRPC is supported alongside parsed RPC receipts.
CPI launches whose rent cannot be independently recovered use the normal fallback
for this opaque-tail variant. No extra RPC is issued to obtain this proof.

For this fixture:
- virtual token reserves: 1059053615030649
- virtual quote reserves: 30395061727
- real token reserves: 779153615030649
- real quote reserves: 395061727
- retained fees: 3061730; rent: 1493520
- curve lamports: 399616977 = real quote + retained fees + rent

Completion / synthetic migration events, unsupported mint flags and unknown
mutations do not produce a tradable projection. When simulation is enabled,
source-slot simulation and fresh mint verification still run. Outgoing buys retain their existing instruction
format and fee/slippage settings. Non-SOL projections preserve quote-token units;
the route's quote conversion cache is unchanged.

Offline tests replay the real receipt and protobuf-normalized form, exercise old
Pump/Stonk cases, broken proofs/layouts, multiple reserve transitions and non-SOL
quote units. A build with populated common settings makes zero account RPC calls,
including when the settings survive a socket disconnect. This is not a mainnet
latency measurement or a same-slot guarantee.

## Existing 271 ms timing

The supplied VPS audit has 270.618 ms from create receipt to submit start:
32.098 ms before executor timing, 225.772 ms build, and 12.748 ms from build end
to submit start. Inside build, account reading consumed 158.644 ms and simulation
30.102 ms; remaining build/IPC work was about 37.026 ms. The 96.170 ms submit ACK
wait occurs after this interval. Removing the account read targets the largest
known component; subtracting it yields about 112 ms as arithmetic, not a measured
new latency. Deployment audit must verify cache availability and the new timing.

Sources:
- https://github.com/pump-fun/pump-public-docs/blob/main/idl/pump.json
- https://github.com/pump-fun/pump-public-docs/blob/main/docs/instructions/TRADE_V3.md
- https://github.com/pump-fun/pump-public-docs/blob/main/docs/instructions/SWEEP_FEES.md
- https://github.com/pump-fun/pump-public-docs/blob/main/docs/SYNTHETIC_MIGRATION.md


## Legacy BuyV2 with the extended event layout (2026-11-06)

Receipt `sCShqJNUppWoqqkKFzXsWHjHm3c1p8XWE6h53eYL26FuJDcj8k8ondLmKx4LGADYjyABnddeCFbTJsY6eXVJ4S4`
(slot 466066210) uses CreateV2 + BuyV2, but its TradeEvent has the same
opaque zero tail previously seen with V3. Capture formerly attached action and
receipt evidence only for V3/ExtendAccount. The Node decoder correctly refused
this opaque tail without corroboration, yielding source-snapshot-ineligible.

Capture now attaches program-attributed actions and receipt evidence for every
Pump snapshot. It performs no RPC. Missing or inconsistent evidence still rejects
opaque-tail projection. BuyV2 fees are paid out, so its proof reconciles curve
lamports minus rent directly to real quote reserves; V3 retained-fee rules remain
specific to V3 actions. This fixture has 998420966890423 pool tokens and 45706761
curve lamports including 1493520 rent. Offline tests cover full RPC and normalized
gRPC receipts, malformed proof, and zero account RPC with warm shared settings.

The supplied VPS audit (checkout 4d9f08a) measured 324.173 ms from source receipt
to submit start. Account reads consumed 230.903 ms: primary was one slot behind
twice, fallback was cooling, and the third primary attempt succeeded. Simulation
consumed 25.869 ms within build, not an additional 291 ms (executor timings are
cumulative). Submit acknowledgement took 102.644 ms. The own transaction appeared
in processed feed 392.250 ms after submit start, including delivery, landing and
feed latency; the audit cannot separate those components. Slot delta was 3.
A warm-path offline test is not a measured VPS latency or same-slot guarantee.


## Cache-only buys (2026-11-10)

Foreground buys now require existing valid cached accounts, blockhash, lookup
tables, epoch data and non-SOL conversion recipes when the route needs them.
Verified source-event projections remain usable. A missing item immediately
returns `buy-cache-miss`; the buy does not fetch it or wait for an in-flight
background read/discovery. A cold worker also skips the buy without awaiting
startup. One-shot builds cannot perform a buy without a cache-backed connection.

Background bootstrap, shared-account recovery and non-SOL recipe persistence/
warming continue. Sell and sweep paths retain their bounded fallback reads.
Freshness, local quote and signing checks remain in force; simulation is
controlled separately by the live buy opt-out below.
Cache-only describes preparation reads, not zero total RPC calls.

A skipped unsigned buy uses the dedicated Telegram message
“沒有快取，跳過買入”. A successful cache-only build persists its policy marker
in the existing order route, so the verified buy summary can display
“使用已有快取快速買入”, including after restart. Unmarked historical orders
are not relabeled. Skipping does not restore consumed hotlist eligibility or
retry the old signal after the cache recovers.


## Live buy simulation opt-out (2026-11-11)

`SOL_BUY_SKIP_SIMULATION=true` (default) omits SDK simulation for live cache-only
buys. Python accepts this only with an explicit `simulationSkipped` marker,
cache-only provenance and an unsigned packet whose CU limit and CU price match
configuration. Malformed skip evidence fails before signing rather than silently
triggering another simulation. The audit records
`simulation_source=skipped-cache-only-buy` and `simulation_skipped_ms`, with no
`simulated_ms` or fabricated successful simulation attestation.

`SOL_BUY_COMPUTE_UNITS=1400000` supplies the fixed limit previously sized from
simulation. The configured total priority-fee budget is preserved. Increasing
the limit reduces the per-CU price for that budget and can affect inclusion;
removing the simulation round trip does not guarantee earlier landing.

Local source-proof, account ownership, mint/tax configuration, quote/minOut,
packet, signer, signal-age and durable submission checks still run. Checks that
require simulated return accounts/inner instructions (fresh mint state and actual
net receipts) no longer run on this live buy path. State changes, insufficient
funds, unexpected transfer behavior or insufficient CU can fail on chain and
incur transaction fees. No missing cache is fetched to enable the skipped path.

Dry-run, sell and sweep continue to simulate. Set
`SOL_BUY_SKIP_SIMULATION=false` to restore the existing buy simulation and reuse
flow. All submission still uses the original source minContextSlot and no
preflight duplication. Nothing in this change submits a trade or deploys a VPS.

## Local preparation work (2026-11-12)

Swap-route decoding used only to warm future quote recipes now runs after the
create entry attempt. It still runs when entry is rejected, and non-SOL quote
warming remains enabled. Create qualification, source snapshots, reservations,
dev protection and durable signed bytes retain their original checks.

The preparation audit adds cumulative `timing_ms.decoded_ms`, `qualified_ms`
and `reserved_ms`, measured from service processing start. Subtract successive
checkpoints for stage durations; they are not independent elapsed times.

Node reuses the derived pool address within one request, while rechecking hint
bindings on every use. Changing mint/quote/launchpad recomputes the derivation;
no account data, reserves or signed transaction is shared across requests.
Fixed event/account discriminators are computed at module load. Actual VPS
latency improvement requires post-deployment audits, not the offline test times.

## Simultaneous signed broadcast (2026-11-12)

`SOL_EXECUTION_SEND_PARALLEL=true` (default) schedules both configured execution
RPCs immediately for signed broadcasts, including buys and dev exits. It only
sends the same durable bytes/signature with the original minContextSlot and
preflight policy. Chain verification and endpoint cooldowns still apply; a
single configured endpoint sends once. Reads and SDK simulations retain their
existing policy. No new provider, tip or fee is introduced.

The first matching signature ACK wins. Invalid/error replies do not cancel a
still-pending peer; unfinished calls are cancelled after success or caller
cancellation. Cancellation does not prove that a provider never broadcast the
transaction. With no valid ACK the executor retains the signed order as unknown
and reconciles that signature rather than signing a replacement.

Buy execution audit now includes request-local `send_diagnostics`: `mode`,
`winner`, `ack_ms`, and per-provider `started_ms`, `send_started_ms`,
`finished_ms`, `outcome`. Times are cumulative from broadcast dispatch, and an
accepted ACK is not a landing timestamp. Diagnostics contain provider labels,
not endpoint URLs, raw transactions or error messages. Health also exposes
`send_parallel` and the existing per-provider win counters.

Set `SOL_EXECUTION_SEND_PARALLEL=false` to restore `SOL_EXECUTION_HEDGE_MS`
(75 ms by default); with parallel disabled, hedge 0 means sequential fallback.
Compare `send_diagnostics`, receive-to-submit latency and `slot_delta` over
multiple live audits after deployment. The offline delayed-provider tests
measure ACK latency only and submit no network transactions.
