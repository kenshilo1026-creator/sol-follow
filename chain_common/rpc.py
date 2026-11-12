"""Shared HTTP RPC client with provider-directed cooldown."""
import asyncio
import time
import aiohttp
from chain_common.public_rpc import report_429


class RpcError(RuntimeError):
    def __init__(self, message, *, details=None):
        super().__init__(message)
        self.details = details or {}


class Priority:
    def __init__(self, cooldown=None):
        self.active = 0
        self.cooldown = {} if cooldown is None else cooldown


class Rpc:
    def __init__(self, session, url, priority, timeout=8, source="python"):
        self.session, self.url, self.priority = session, url, priority
        self.timeout = timeout
        self.source = source
        self.methods = {}
        self.calls = self.errors = self.limited = 0
        self.local_cooldown = 0

    async def call(self, method, params):
        remaining = max(self.local_cooldown, self.priority.cooldown.get(self.url, 0))-time.monotonic()
        if remaining > 0:
            scope='endpoint' if self.priority.cooldown.get(self.url,0)>=self.local_cooldown else 'client'
            raise RpcError('endpoint-cooling', details={'cooldown_remaining_ms': round(remaining*1000),'cooldown_scope':scope})
        self.calls += 1
        self.methods[method] = self.methods.get(method, 0) + 1
        try:
            async with self.session.post(self.url, json={'jsonrpc':'2.0','id':1,'method':method,'params':params},
                                         timeout=aiohttp.ClientTimeout(total=self.timeout)) as response:
                if response.status == 429:
                    self.limited += 1
                    report_429(self.source,method,"HTTP")
                    try:
                        delay = max(1, min(120, float(response.headers.get('Retry-After', '10'))))
                    except ValueError:
                        delay = 10
                    self.priority.cooldown[self.url] = time.monotonic()+delay
                    raise RpcError('HTTP-429')
                if response.status != 200:
                    raise RpcError(f'HTTP-{response.status}')
                # Do not put provider response bodies / URLs / credentials in logs.
                body = await response.json()
                if 'error' in body:
                    code = body['error'].get('code', 'unknown')
                    message = str(body['error'].get('message','')).lower()
                    limited = code in (429, '429') or any(s in message for s in ('too many requests','rate limit'))
                    if limited:
                        self.limited += 1
                        report_429(self.source,method,'JSON-RPC')
                    if limited:
                        self.priority.cooldown[self.url] = time.monotonic()+10
                    elif code == -32005:
                        self.local_cooldown = time.monotonic()+10
                    context = body['error'].get('data')
                    slot = context.get('contextSlot') if isinstance(context, dict) else None
                    raise RpcError(f'{method}:RPC-{code}', details={'context_slot': slot,'rate_limited':limited})
                if 'result' not in body:
                    raise RpcError('RPC-missing-result')
                return body['result']
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            self.errors += 1
            raise RpcError(f'{method}:{type(exc).__name__}') from None

    def snapshot(self):
        return {'calls': self.calls, 'errors': self.errors, 'rate_limited': self.limited,
                'source': self.source, 'methods': dict(self.methods)}

    async def transaction(self, signature, commitment='confirmed'):
        return await self.call('getTransaction', [signature, {'encoding':'jsonParsed',
                               'commitment':commitment,'maxSupportedTransactionVersion':1}])


class ReadCache:
    def __init__(self, rpc):
        self.rpc = rpc
        self.blockhash = None
        self.balance = None
        self.rent = None
        self.updated = 0.0

    async def refresh(self, wallet):
        block = await self.rpc.call('getLatestBlockhash', [{'commitment':'confirmed'}])
        balance = (await self.rpc.call('getBalance', [wallet, {'commitment':'confirmed'}]))['value'] if wallet else None
        rent = self.rent
        if rent is None:
            rent = await self.rpc.call('getMinimumBalanceForRentExemption', [165, {'commitment':'confirmed'}])
        self.blockhash, self.balance, self.rent = block, balance, rent
        self.updated = time.monotonic()

    def fresh(self):
        return self.blockhash is not None and time.monotonic()-self.updated < 5
