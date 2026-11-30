# Dedicated blockhash refresh RPC

Set `SOL_BLOCKHASH_RPC_HTTP_URL` to the full **Solana mainnet** HTTP endpoint from
your provider dashboard, in the VPS `.env`. Keep credentials out of chat/logs/Git.
For NodeReal, use its Solana endpoint, not an EVM endpoint.

```dotenv
SOL_BLOCKHASH_RPC_HTTP_URL=https://open-platform.nodereal.io/YOUR_API_KEY/solana/
SOL_BLOCKHASH_REFRESH_MS=3000
SOL_BLOCKHASH_CACHE_TTL_MS=5000
```

Restart `sol-follow.service` after updating code and configuration. A blank URL
keeps the existing execution RPC selection. A configured URL is used only by the
background blockhash cache: mainnet genesis verification and getLatestBlockhash.
Funding history, account recovery, simulation and transaction submission routing
are unchanged. Dedicated refresh has no fallback to Alchemy or public RPC.

The existing cache TTL, slot-age and fork guards remain. Refresh still yields to
trading and obeys cache recovery pause. A failed refresh can use a previous hash
only while it remains valid under those guards. Cache-only buys skip on a miss.
This separates refresh endpoint cooldowns; it does not eliminate Alchemy 429s
from history or guarantee that Alchemy transaction submission is available.

Health reports `blockhash_refresh` with `dedicated` and hostname only. Confirm it
shows the expected hostname after restart. To probe the configured provider
without signing or broadcasting:

```bash
cd ~/sol-follow
.venv/bin/python -B -m features.audit.blockhash_probe --max-age 10
```

The bounded probe now uses only the dedicated URL when configured, otherwise the
existing execution endpoints. It additionally checks hash validity and height;
it is not a sustained 429 or landing-speed test. Actual NodeReal account access,
quota and latency must be verified on the VPS with the user's own endpoint.
