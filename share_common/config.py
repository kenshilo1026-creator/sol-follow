"""Explicit local dotenv; environment overrides file, no parent config imports."""
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
from urllib.parse import quote, urlparse
from dotenv import dotenv_values
from solders.keypair import Keypair
from chain_common.primitives import pubkey, PRIVACY, pda

ROOT = Path(__file__).resolve().parents[1]


def boolean(v):
    if str(v).lower() not in {'true', 'false', '1', '0', 'yes', 'no'}:
        raise ValueError('invalid-boolean')
    return str(v).lower() in {'true', '1', 'yes'}


def lamports(v):
    try:
        n = Decimal(str(v)) * 10**9
        if not n.is_finite() or n != n.to_integral_value() or not 0 <= n < 2**64:
            raise ValueError('invalid-sol-amount')
        return int(n)
    except InvalidOperation as exc:
        raise ValueError('invalid-sol-amount') from exc


def market_cap_micros(value):
    try:
        n=Decimal(str(value))*10**9
        if not n.is_finite() or n!=n.to_integral_value() or not 0<=n<10**24:
            raise ValueError('invalid-market-cap-usd-k')
        return int(n)
    except InvalidOperation as exc:
        raise ValueError('invalid-market-cap-usd-k') from exc


def usd_micros(value):
    try:
        n=Decimal(str(value))*10**6
        if not n.is_finite() or n!=n.to_integral_value() or not 0<=n<10**24:
            raise ValueError('invalid-minimum-buy-usd')
        return int(n)
    except InvalidOperation as exc:
        raise ValueError('invalid-minimum-buy-usd') from exc


def hours_to_seconds(value, minimum=60):
    try:
        seconds = Decimal(str(value)) * 3600
        if (not seconds.is_finite() or seconds != seconds.to_integral_value()
                or not minimum <= seconds <= 30*86400):
            raise ValueError('invalid-hour-duration')
        return int(seconds)
    except InvalidOperation as exc:
        raise ValueError('invalid-hour-duration') from exc


def minutes_to_seconds(value):
    """Aged funding: zero disables; fractional minutes need whole seconds."""
    try:
        seconds=Decimal(str(value))*60
        if (not seconds.is_finite() or seconds!=seconds.to_integral_value()
                or not 0<=seconds<=30*86400):
            raise ValueError('invalid-aged-funding-minutes')
        return int(seconds)
    except InvalidOperation as exc:
        raise ValueError('invalid-aged-funding-minutes') from exc


def usdc_units(value):
    try:
        n = Decimal(str(value)) * 10**6
        if not n.is_finite() or n != n.to_integral_value() or not 0 < n < 2**64:
            raise ValueError('invalid-funding-usdc-amount')
        return int(n)
    except InvalidOperation:
        raise ValueError('invalid-funding-usdc-amount') from None


def percent(value):
    try:
        result = Decimal(str(value))
        if not result.is_finite() or not Decimal('0.01') <= result <= 20:
            raise ValueError('invalid-slippage-percent')
        return result
    except InvalidOperation as exc:
        raise ValueError('invalid-slippage-percent') from exc


def risk_bps(value):
    try:
        n = Decimal(str(value)) * 100
        if not n.is_finite() or not 0 <= n <= 2000 or n != n.to_integral_value():
            raise ValueError('invalid-risk-percent')
        return int(n)
    except InvalidOperation as exc:
        raise ValueError('invalid-risk-percent') from exc


def optional_dev_limit(value):
    if value is None or str(value).strip() == '':
        return None
    try:
        result = Decimal(str(value))
        if not result.is_finite() or result < 0 or result > 10**30:
            raise ValueError('invalid-dev-holding-limit')
        return result
    except InvalidOperation:
        raise ValueError('invalid-dev-holding-limit') from None


def cex_load(path):
    groups = json.loads(Path(path).read_text(encoding='utf-8'))['exchanges']
    result = {}
    for exchange, rows in groups.items():
        for addr in rows:
            if addr.startswith('0x'):
                continue
            pubkey(addr)
            if addr in result and result[addr] != exchange:
                raise ValueError('cex-address-has-conflicting-labels')
            result[addr] = exchange
    return result


@dataclass(frozen=True)
class Config:
    root: Path
    data: Path
    dry_run: bool
    rpc: str = field(repr=False)
    ws: str = field(repr=False)
    cex: dict
    source_programs: tuple
    privacy_pools: tuple
    min_funding: int
    max_funding: int
    hotlist_ttl: int
    n: int
    window: int
    remaining: bool
    signal_age: int
    buy_amount: int
    slippage_percent: Decimal
    min_liquidity: int
    backfill_age: int
    db_max: int
    db_target: int
    min_disk_free: int
    audit_retention: int
    wallet_keypair: Keypair | None = field(repr=False)
    wallet_address: str
    telegram_token: str
    telegram_chat: str
    strategy: str = 'sol-follow-v1'
    alchemy_key: str = field(default='', repr=False)
    feed_mode: str = 'websocket'
    grpc_endpoint: str = 'https://solana-mainnet.streaming.alchemy.com'
    public_timeout: float = 2.0
    history_rps: int = 2
    holder_check_enabled: bool = True
    holder_check_seconds: int = 10
    min_holders: int = 5
    take_profit_poll_seconds: int = 5
    take_profit_rules_path: str = "take_profit_rules.json"
    funding_workers: int = 4
    funding_alchemy_rps: int = 8
    max_prelaunch_tx: int = 10
    lineage_enabled: bool = True
    lineage_max_hops: int = 1
    lineage_max_parent_transfers: int = 10
    max_quote_token_tax_bps: int = 390
    max_token_tax_bps: int = 390
    max_price_impact_bps: int = 200
    quote_cache_ttl_ms: int = 2000
    quote_cache_accounts: int = 512
    cache_max_failures: int = 5
    hotlist_commitment: str = 'confirmed'
    ignore_observed_buy: int = 100_000_000
    ignore_observed_buy_usd_micros: int = 10_000_000
    min_observed_buy_usd_micros: int = 50_000_000
    min_observed_buy: int = 500_000_000
    max_observed_buy: int = 5_000_000_000
    max_observed_buy_usd_micros: int = 500_000_000
    blockhash_cache_ttl_ms: int = 5000
    blockhash_refresh_ms: int = 3000
    blockhash_rpc_http: str = field(default='', repr=False)
    max_market_cap_usd_micros: int = 0
    max_dev_holding_tokens: Decimal | None = Decimal('60000000')
    min_funding_usdc: int = 50_000_000
    max_funding_usdc: int = 800_000_000
    min_funding_age_seconds: int = 0
    funding_ws: str = field(default='', repr=False)
    execution_http: str = field(default='', repr=False)
    execution_fallback_http: str = field(default='', repr=False)
    execution_ws: str = field(default='', repr=False)
    execution_timeout: float = 4.0
    priority_fee_lamports: int = 200_000
    buy_skip_simulation: bool = True
    buy_compute_units: int = 1_400_000
    require_social_link: bool = True
    metadata_timeout_ms: int = 400
    local_create_build: bool = True
    execution_hedge_ms: int = 75
    execution_send_parallel: bool = True

    @property
    def execution_rpc_url(self):
        return self.execution_http or (self.funding_history_url if self.alchemy_key else self.rpc)

    @property
    def execution_fallback_url(self):
        if self.execution_fallback_http:
            return self.execution_fallback_http if self.execution_fallback_http != self.execution_rpc_url else ''
        candidates = ([self.funding_history_url] if self.alchemy_key else []) + [self.rpc]
        return next((url for url in candidates if url != self.execution_rpc_url), '')

    @property
    def execution_ws_url(self):
        if self.execution_ws:return self.execution_ws
        if self.alchemy_key and self.ws.rstrip('/') in (
                'wss://api.mainnet-beta.solana.com','wss://api.mainnet.solana.com'):
            return 'wss://solana-mainnet.streaming.alchemy.com/v2/'+quote(self.alchemy_key,safe='')
        return self.ws

    @property
    def market_ws_urls(self):
        # Account-cache defaults must not collapse independent exit monitors
        # onto one provider. An explicit execution WSS still takes precedence.
        return tuple(dict.fromkeys([self.execution_ws or self.ws, self.funding_ws_url]))

    @property
    def funding_ws_url(self):
        if self.funding_ws:return self.funding_ws
        if self.alchemy_key and self.ws.rstrip('/') in (
                'wss://api.mainnet-beta.solana.com','wss://api.mainnet.solana.com'):
            return 'wss://solana-mainnet.streaming.alchemy.com/v2/'+quote(self.alchemy_key,safe='')
        return self.ws

    @property
    def funding_ws_provider(self):
        from urllib.parse import urlparse
        host=urlparse(self.funding_ws_url).hostname or ''
        return 'alchemy' if host.endswith('.alchemy.com') else 'configured'

    @property
    def buy_only_aged_minutes(self):
        return Decimal(self.min_funding_age_seconds)/60

    @property
    def buy_trigger(self):
        return 'dev-create'

    @property
    def mode(self):
        return 'dry' if self.dry_run else 'live'

    @property
    def funding_history_provider(self):
        return 'alchemy' if self.alchemy_key else 'configured-public'

    @property
    def funding_history_url(self):
        if self.alchemy_key:
            return 'https://solana-mainnet.g.alchemy.com/v2/'+quote(self.alchemy_key,safe='')
        return self.rpc

    @property
    def http_policy(self):
        return 'alchemy-source-history-public-funding-alchemy-fallback' if self.alchemy_key else 'configured-public-only'


def load(root=ROOT, env=None):
    root = Path(root).resolve()
    values = {**dotenv_values(root/'.env'), **(os.environ if env is None else env)}
    def get(k, default):
        return values.get(k, default)
    def integer(k, default, lo, hi):
        n = int(get(k, default))
        if not lo <= n <= hi:
            raise ValueError(f'{k}: outside {lo}..{hi}')
        return n
    def addresses(k):
        rows = tuple(x.strip() for x in get(k, '').split(',') if x.strip())
        for row in rows:
            pubkey(row)
        return tuple(dict.fromkeys(rows))
    key = get('ALCHEMY_API_KEY', '') or get('SOL_ALCHEMY_API_KEY', '')
    if any(c.isspace() for c in key) or any(c in key for c in '/?#'):
        raise ValueError('invalid-alchemy-api-key')
    rpc = get('SOL_RPC_HTTP_URL', 'https://api.mainnet-beta.solana.com')
    ws = get('SOL_RPC_WS_URL', 'wss://api.mainnet-beta.solana.com')
    feed_mode = get('SOL_FEED_MODE', 'auto')
    if feed_mode == 'auto':
        feed_mode = 'alchemy_grpc' if key else 'websocket'
    if feed_mode not in ('alchemy_grpc', 'websocket') or (feed_mode == 'alchemy_grpc' and not key):
        raise ValueError('alchemy-grpc-requires-api-key-or-invalid-feed-mode')
    hotlist_commitment = get('SOL_HOTLIST_COMMITMENT', 'processed' if feed_mode == 'alchemy_grpc' else 'confirmed')
    if hotlist_commitment not in ('processed', 'confirmed') or (hotlist_commitment == 'processed' and feed_mode != 'alchemy_grpc'):
        raise ValueError('processed-hotlist-requires-alchemy-grpc')
    maximum_buy = lamports(get('SOL_FOLLOW_MAX_SOL', '5'))
    minimum_buy = lamports(get('SOL_FOLLOW_MIN_SOL', '0.5'))
    ignore_buy = lamports(get('SOL_FOLLOW_IGNORE_SOL', '0.1'))
    if not ignore_buy <= minimum_buy <= maximum_buy:
        raise ValueError('invalid-target-buy-sol-range')
    maximum_usd = usd_micros(get('SOL_FOLLOW_MAX_USD','500'))
    minimum_usd = usd_micros(get('SOL_FOLLOW_MIN_USD','50'))
    ignore_usd = usd_micros(get('SOL_FOLLOW_IGNORE_USD','10'))
    if maximum_usd<=0 or not ignore_usd<=minimum_usd<=maximum_usd:
        raise ValueError('invalid-target-buy-usd-range')
    if maximum_buy <= 0:
        raise ValueError('invalid-target-buy-limit')
    endpoint = get('SOL_ALCHEMY_GRPC_ENDPOINT', 'https://solana-mainnet.streaming.alchemy.com')
    parsed = urlparse(endpoint)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path not in ('', '/')):
        raise ValueError('invalid-grpc-endpoint')
    for url, schemes in ((rpc, {'https', 'http'}), (ws, {'wss', 'ws'})):
        if urlparse(url).scheme not in schemes or not urlparse(url).hostname:
            raise ValueError('invalid-rpc-url')
    for name, schemes in (('SOL_BLOCKHASH_RPC_HTTP_URL', {'https','http'}),
                          ('SOL_EXECUTION_RPC_HTTP_URL', {'https','http'}),
                          ('SOL_EXECUTION_RPC_FALLBACK_HTTP_URL', {'https','http'}),
                          ('SOL_EXECUTION_RPC_WS_URL', {'wss','ws'})):
        value = get(name, '') or ''
        if value and (urlparse(value).scheme not in schemes or not urlparse(value).hostname):
            raise ValueError('invalid-execution-rpc-url')
    programs, pools = addresses('SOL_HOTLIST_SOURCE_CONTRACT'), addresses('SOL_PRIVACY_POOL_ADDRESSES')
    if any(a != PRIVACY for a in programs) or any(a != pda([b'tree_token'], PRIVACY) for a in pools):
        raise ValueError('unsupported-source-program-or-pool')
    if bool(programs) != bool(pools):
        raise ValueError('privacy-program-and-pool-required-together')
    amount = lamports(get('SOL_BUY_AMOUNT_SOL', '0.01'))
    low, high = lamports(get('SOL_HOTLIST_MIN_FUNDING_SOL', '0.01')), lamports(get('SOL_HOTLIST_MAX_FUNDING_SOL', '100'))
    if amount <= 0 or high < low:
        raise ValueError('invalid-amount-range')
    usdc_low = usdc_units(get('SOL_HOTLIST_MIN_FUNDING_USDC', '50'))
    usdc_high = usdc_units(get('SOL_HOTLIST_MAX_FUNDING_USDC', '800'))
    if usdc_high < usdc_low:
        raise ValueError('invalid-funding-usdc-range')
    maximum = integer('SOL_DB_MAX_BYTES', 2*1024**3, 1024**2, 1024**4)
    target = integer('SOL_DB_TARGET_BYTES', 1536*1024**2, 512*1024, maximum-1)
    dry = boolean(get('DRY_RUN', 'true'))
    secret = get('SOL_WALLET_ADDRESS', '') or ''
    wallet = None
    if secret:
        try:
            wallet = Keypair.from_base58_string(secret)
        except ValueError:
            raise ValueError('SOL_WALLET_ADDRESS: invalid-base58-private-key') from None
    address = str(wallet.pubkey()) if wallet is not None else ''
    if not dry and wallet is None:
        raise ValueError('live-requires-SOL_WALLET_ADDRESS-private-key')
    return Config(
        root=root, data=root/'data', dry_run=dry, rpc=rpc, ws=ws,
        funding_ws=get('SOL_FUNDING_WS_URL','') or '',
        execution_http=get('SOL_EXECUTION_RPC_HTTP_URL','') or '',
        blockhash_rpc_http=get('SOL_BLOCKHASH_RPC_HTTP_URL','') or '',
        execution_fallback_http=get('SOL_EXECUTION_RPC_FALLBACK_HTTP_URL','') or '',
        execution_ws=get('SOL_EXECUTION_RPC_WS_URL','') or '',
        execution_timeout=integer('SOL_EXECUTION_RPC_TIMEOUT_MS',4000,100,8000)/1000,
        execution_hedge_ms=integer('SOL_EXECUTION_HEDGE_MS',75,0,1000),
        execution_send_parallel=boolean(get('SOL_EXECUTION_SEND_PARALLEL','true')),
        cex=cex_load(root/'cex_addresses.json'), source_programs=programs, privacy_pools=pools,
        min_funding=low, max_funding=high,
        min_funding_usdc=usdc_low, max_funding_usdc=usdc_high,
        hotlist_ttl=hours_to_seconds(get('SOL_HOTLIST_TTL_HOUR', '24')),
        min_funding_age_seconds=minutes_to_seconds(get('SOL_BUY_ONLY_AGED_MINUTES','0')),
        n=integer('SOL_FOLLOW_MIN_WALLETS', 3, 1, 10000),
        window=integer('SOL_FOLLOW_WINDOW_SECONDS', 120, 1, 86400),
        remaining=boolean(get('SOL_FOLLOW_REQUIRE_REMAINING_POSITION', 'true')),
        signal_age=integer('SOL_SIGNAL_MAX_AGE_SECONDS', 15, 1, 300), buy_amount=amount,
        priority_fee_lamports=lamports(get('SOL_PRIORITY_FEE_SOL', '0.0002')),
        buy_skip_simulation=boolean(get('SOL_BUY_SKIP_SIMULATION','true')),
        buy_compute_units=integer('SOL_BUY_COMPUTE_UNITS',1400000,1,1400000),
        require_social_link=boolean(get('SOL_REQUIRE_SOCIAL_LINK','true')),
        metadata_timeout_ms=integer('SOL_METADATA_TIMEOUT_MS',400,50,2000),
        local_create_build=boolean(get('SOL_LOCAL_CREATE_BUILD', 'true')),
        slippage_percent=percent(get('SOL_SLIPPAGE_PERCENT', '2')),
        min_liquidity=lamports(get('SOL_MIN_POOL_LIQUIDITY_SOL', '10')),
        backfill_age=integer('SOL_BACKFILL_MAX_AGE_SECONDS', 3600, 60, 86400),
        db_max=maximum, db_target=target,
        min_disk_free=integer('SOL_MIN_DISK_FREE_BYTES', 256*1024**2, 1024**2, 1024**4),
        audit_retention=hours_to_seconds(get('SOL_AUDIT_RETENTION_HOUR', '72'), minimum=3600),
        wallet_keypair=wallet, wallet_address=address,
        telegram_token=get('TELEGRAM_BOT_TOKEN', ''), telegram_chat=get('TELEGRAM_CHAT_ID', ''),
        alchemy_key=key, feed_mode=feed_mode,
        grpc_endpoint=endpoint,
        public_timeout=integer('SOL_PUBLIC_RPC_TIMEOUT_MS', 2000, 100, 8000)/1000,
        history_rps=integer('SOL_BACKGROUND_RPC_RPS', 2, 1, 20),
        holder_check_enabled=boolean(get('SOL_POST_BUY_HOLDER_CHECK_ENABLED','true')),
        holder_check_seconds=integer('SOL_POST_BUY_HOLDER_CHECK_SECONDS',10,1,300),
        min_holders=integer('SOL_POST_BUY_MIN_HOLDERS',5,1,1000),
        take_profit_poll_seconds=integer('SOL_TAKE_PROFIT_POLL_SECONDS',5,1,300),
        take_profit_rules_path=get('SOL_TAKE_PROFIT_RULES_PATH','take_profit_rules.json'),
        funding_workers=integer('SOL_FUNDING_WORKERS', 4, 1, 8),
        funding_alchemy_rps=integer('SOL_FUNDING_ALCHEMY_RPS', 8, 1, 20),
        max_prelaunch_tx=integer('SOL_MAX_PRELAUNCH_TX',10,1,999),
        lineage_enabled=boolean(get('SOL_LINEAGE_ENABLED','true')),
        lineage_max_hops=integer('SOL_LINEAGE_MAX_HOPS',1,0,1),
        lineage_max_parent_transfers=integer('SOL_LINEAGE_MAX_PARENT_TRANSFERS',10,1,100),
        max_quote_token_tax_bps=risk_bps(get('SOL_MAX_QUOTE_TOKEN_TAX_PERCENT', '3.9')),
        max_token_tax_bps=risk_bps(get('SOL_MAX_TOKEN_TAX_PERCENT', '3.9')),
        max_price_impact_bps=risk_bps(get('SOL_MAX_PRICE_IMPACT_PERCENT', '2')),
        quote_cache_ttl_ms=integer('SOL_QUOTE_CACHE_TTL_MS', 2000, 100, 5000),
        quote_cache_accounts=integer('SOL_QUOTE_CACHE_ACCOUNTS', 512, 32, 2048),
        cache_max_failures=integer('SOL_CACHE_MAX_FAILURES', 5, 1, 100),
        hotlist_commitment=hotlist_commitment, max_observed_buy=maximum_buy, min_observed_buy=minimum_buy,
        min_observed_buy_usd_micros=minimum_usd, max_observed_buy_usd_micros=maximum_usd,
        ignore_observed_buy=ignore_buy, ignore_observed_buy_usd_micros=ignore_usd,
        max_market_cap_usd_micros=market_cap_micros(get('SOL_FOLLOW_MAX_MARKET_CAP_USD_K','0')),
        max_dev_holding_tokens=optional_dev_limit(get('SOL_DEV_MAX_HOLDING_TOKENS','60000000')),
        blockhash_cache_ttl_ms=integer('SOL_BLOCKHASH_CACHE_TTL_MS',5000,1000,10000),
        blockhash_refresh_ms=integer('SOL_BLOCKHASH_REFRESH_MS',3000,250,3000),
    )
