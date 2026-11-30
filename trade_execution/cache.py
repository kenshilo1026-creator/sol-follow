"""A bounded active cache backed by permanent seen-mint and route records."""
import asyncio
from chain_common.public_rpc import sdk_event
from collections import OrderedDict
import json
import time
from pathlib import Path
from chain_common.primitives import WSOL
from features.database.quote_cache import SeenTokens
from trade_execution.builder import BuildError, payload_for, child_environment, result_or_error, buy_deadline


class CachedBuilder:
    # exchange() carries activeTrades in the build message itself.
    priority_with_request = True

    def __init__(self, config, store, notices, priority):
        self.config, self.notices, self.priority = config, notices, priority
        self.seen = SeenTokens(store)
        self.process = self.reader = None
        self.worker_ready = None
        self.worker_started = None
        self.worker_boot_ms = None
        self.warmed_process = None
        self.start_lock = asyncio.Lock()
        self.write_lock = asyncio.Lock()
        self.pending = {}
        self.progress = {}
        self.counter = 0
        self.queue = OrderedDict()
        self.shared_queue = OrderedDict()
        self.shared_seen = set()
        self.recent = OrderedDict()
        self.stats = {}
        self.recovery_state = {}
        self.closed = False

    def enqueue(self, request, wallet):
        mint = request.get('quoteMint') or request['mint']
        now = time.monotonic()
        if now - self.recent.get(mint, -1000) < 30:
            return
        self.recent.pop(mint, None)
        self.recent[mint] = now
        self.queue[mint] = (request, wallet)
        self.queue.move_to_end(mint)
        while len(self.queue) > 128:
            self.queue.popitem(last=False)
        while len(self.recent) > 512:
            self.recent.popitem(last=False)

    def observe(self, route):
        if route.quote_mint == WSOL:
            return
        request = self.seen.remember(route.request(), route.trade.wallet)
        if request.get('swapRecipe') and not self.seen.recipe(request['quoteMint']):
            self.seen.save_recipe(request['quoteMint'], request['swapRecipe'])
        self.enqueue(request, route.trade.wallet)

    def observe_create(self, item, enqueue=True):
        from launchpads.factories import enabled
        if not enabled(item):return
        # Config addresses decoded from initialize are useful before this mint
        # becomes eligible. No RPC is awaited by the create/event handler.
        if item.launchpad=='stonk' and item.flags.get('config'):
            key=item.flags['config']
            if key not in self.shared_seen:
                self.shared_queue[key]=dict(route='stonk_native_curve' if item.quote_mint==WSOL else 'sol_to_stonk_curve',
                    mint=item.mint,quoteMint=item.quote_mint,pool=item.pool,minSlot=item.slot,lookupTables=[],
                    tokenProgram=item.base_token_program,quoteProgram=item.quote_token_program,
                    createHint=dict(version=1,mint=item.mint,quoteMint=item.quote_mint,pool=item.pool,
                                    slot=item.slot,launchpad=item.launchpad,config=key))
                while len(self.shared_queue)>128:self.shared_queue.popitem(last=False)
        if item.quote_mint == WSOL:
            return
        from launchpads import stonk
        request = dict(route='sol_to_stonk_curve' if item.launchpad == stonk.NAME else 'sol_to_pump_curve',
                       mint=item.mint, quoteMint=item.quote_mint, tokenProgram=item.base_token_program,
                       quoteProgram=item.quote_token_program, pool=item.pool, minSlot=item.slot,
                       lookupTables=[], primeAccounts=[item.mint, item.quote_mint, item.pool])
        request = self.seen.remember(request, item.user)
        if enqueue:
            self.enqueue(request, item.user)

    async def import_creates(self):
        """Retain creations already known before the cache was introduced."""
        from dataclasses import fields
        from launchpads.create_types import Create
        cursor = 0
        while True:
            if self.priority.active:
                await asyncio.sleep(0.2)
                continue
            rows = self.seen.store.rows('funding',
                'SELECT rowid,detail FROM launch_creates WHERE rowid>? AND quote_mint!=? '
                "AND status!='invalid' AND mint NOT IN (SELECT mint FROM seen_non_sol) ORDER BY rowid LIMIT 100", (cursor, WSOL))
            if not rows:
                return
            for row in rows:
                detail = json.loads(row['detail'])
                item = Create(**{f.name: detail[f.name] for f in fields(Create)})
                self.observe_create(item, enqueue=False)
                cursor = row['rowid']
            await asyncio.sleep(0)

    async def start(self):
        async with self.start_lock:
            if self.closed:
                raise BuildError('route-builder-closed')
            if self.process and self.process.returncode is None:
                return
            # Finish the old reader before assigning requests to a new child.
            if self.reader:
                await self.reader
            self.process = await asyncio.create_subprocess_exec(
                'node', str(Path(__file__).parent/'sdk'/'worker.cjs'), cwd=self.config.root,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, env=child_environment(), limit=200000)
            self.worker_started = time.monotonic()
            self.worker_ready = None
            self.worker_boot_ms = None
            self.reader = asyncio.create_task(self.read(self.process))

    async def read(self, process):
        try:
            while line := await process.stdout.readline():
                row = json.loads(line)
                if row.get("worker") == "ready":
                    boot = row.get("boot_ms")
                    if process is self.process and type(boot) in (int,float) and 0 <= boot <= 3600000:
                        self.worker_ready = process
                        self.worker_boot_ms = round(boot,3)
                    continue
                if row.get('event')=='cache-stats':
                    if process is self.process and isinstance(row.get('stats'),dict):
                        self.stats=row['stats']
                    continue
                if row.get('event')=='cache-recovery':
                    if process is self.process:self.cache_recovery(row)
                    continue
                if sdk_event(row):
                    continue
                if row.get('recipe'):
                    try:
                        self.seen.save_recipe(row['quoteMint'], row['recipe'])
                    except Exception:
                        self.notices.emit('quote cache persistence deferred', {}, key='cache-persist', interval=60)
                    continue
                if 'progress' in row:
                    identifier=row.get('id');detail=row['progress']
                    # Only fixed stage names and finite elapsed numbers cross
                    # into audit. Never persist SDK arguments or provider URLs.
                    stages={'received','build','ready','getMultipleAccountsInfo','getMultipleAccountsInfoAndContext',
                            'getAccountInfo','getAccountInfoAndContext','getLatestBlockhash',
                            'getAddressLookupTable','getEpochInfo','simulateTransaction','localCreateShared'}
                    if (identifier in self.pending and isinstance(detail,dict) and detail.get('stage') in stages
                            and detail.get('phase') in ('start','end') and type(detail.get('ms')) in (int,float)
                            and 0<=detail['ms']<=3600000):
                        events=self.progress.setdefault(identifier,[])
                        events.append({key:detail[key] for key in ('stage','phase','ms')})
                        del events[:-24]
                    continue
                future = self.pending.get(row.get('id'))
                if future and not future.done():
                    if row.get('stats'):
                        self.stats = row['stats']
                    future.set_result(row)
        except (ValueError, OSError):
            pass
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(BuildError('route-builder-stopped'))

    def cache_recovery(self, row):
        reasons={'websocket-close','websocket-error','subscription-failed','repair-failed','warm-failed','blockhash-failed'}
        count,limit=row.get('failures'),row.get('limit')
        if (type(count) is not int or type(limit) is not int or not 0<=count<=100
                or not 1<=limit<=100 or type(row.get('paused')) is not bool or row.get('reason') not in reasons):return
        previous=self.recovery_state
        # A child restart or stale response must never reopen the service latch.
        if previous.get('paused'):return
        self.recovery_state={key:row[key] for key in ('failures','limit','paused','reason')}
        kind='cache recovery paused' if row['paused'] else 'cache recovery restored' if count==0 else 'cache recovery failed'
        alert=row['paused'] or count==1 or (count==0 and previous.get('failures',0)>0)
        self.notices.emit(kind,self.recovery_state.copy(),alert=alert,key=kind,interval=0)

    async def request(self, request, wallet, warm=False, operation="build", minimum_usd=None, sell_amount=None):
        payload = payload_for(self.config, request, wallet)
        payload.update(prewarm=warm, operation=operation,
                       buyCacheOnly=operation=='build' and not warm and sell_amount is None and not request.get('side'), limitAmount=str(self.config.max_observed_buy),
                       minimumUsdMicros=str(self.config.min_observed_buy_usd_micros if minimum_usd is None else minimum_usd),
                       maximumUsdMicros=str(self.config.max_observed_buy_usd_micros),
                       marketCapEnabled=operation in ('market_cap','quote_minimum','quote_limit','warm_limit'),
                       cacheGeneration=self.seen.store.stream_state("processed_cache_generation",0),cache={'ttlMs': self.config.quote_cache_ttl_ms,
                                         'maxAccounts': self.config.quote_cache_accounts,'commitment':self.config.hotlist_commitment},
                       blockhashRpc=self.config.blockhash_rpc_http,
                       blockhashCache={'ttlMs':self.config.blockhash_cache_ttl_ms,'refreshMs':self.config.blockhash_refresh_ms})
        if sell_amount is not None:payload.update(side='sell',amount=str(sell_amount))
        if request['route'] in ('sol_to_stonk_curve','sol_to_pump_curve'):
            payload['swapRecipe'] = self.seen.recipe(request['quoteMint']) or request.get('swapRecipe')
        return await self.exchange(payload)

    async def set_priority(self, active):
        await self.exchange({"operation":"priority","active":active})

    async def exchange(self, payload):
        background=payload.get("prewarm") or payload.get("operation") in ("warm_limit","bootstrap","shared_warm","quote_warm")
        if background and self.recovery_state.get('paused'):raise BuildError('cache-recovery-paused')
        payload.update(cacheMaxFailures=self.config.cache_max_failures,cacheRecoveryState=self.recovery_state.copy())
        expires=payload.get('buySignalExpiresAtMs') if not background else None
        remaining=expires/1000-time.time() if type(expires) in (int,float) else None
        if remaining is not None and remaining<=0:raise BuildError('signal-expired')
        timeout=None if background else min(30,remaining) if remaining is not None else 30
        began=time.monotonic();phase='worker-start';identifier=None;process=None
        try:
            # One deadline includes worker start, stdin backpressure and reply.
            # An unsigned buy cannot usefully outlive its original signal.
            async with asyncio.timeout(timeout):
                await self.start()
                process=self.process
                self.counter += 1
                identifier = self.counter
                future = asyncio.get_running_loop().create_future()
                self.pending[identifier] = future
                phase='worker-write'
                async with self.write_lock:
                    payload["activeTrades"]=self.priority.active
                    if payload.get("operation")=="priority":payload["active"]=self.priority.active
                    process.stdin.write((json.dumps({'id': identifier, 'input': payload})+'\n').encode())
                    await process.stdin.drain()
                phase='worker-response'
                row=await future
                result_or_error(row)
                return row['result']
        except (TimeoutError,BuildError) as exc:
            diagnostic={'phase':phase,'elapsed_ms':round((time.monotonic()-began)*1000,3),
                        'timeout_s':timeout,'progress':list(self.progress.get(identifier,())),
                        'worker_ready':process is not None and self.worker_ready is process,
                        'worker_boot_ms':self.worker_boot_ms if process is self.process else None,
                        'worker_age_ms':round((time.monotonic()-self.worker_started)*1000,3)
                            if process is self.process and self.worker_started is not None else None}
            if isinstance(exc,TimeoutError):
                # Preserve the existing hung-worker recovery, but never kill a
                # replacement child created by another concurrent request.
                if process is not None and process is self.process:
                    if process.returncode is None:process.kill()
                    if self.reader:await self.reader
                exc=BuildError('signal-expired' if remaining is not None and remaining<=30 else 'route-builder-timeout')
            exc.builder_details=diagnostic
            raise exc
        finally:
            if identifier is not None:
                future=self.pending.pop(identifier,None)
                if future is not None:
                    if not future.done():future.cancel()
                    elif not future.cancelled():future.exception()
                self.progress.pop(identifier,None)

    async def market_cap(self,route):
        return await self.request(route.request(),self.config.wallet_address or route.trade.wallet,operation='market_cap')

    async def quote_ignore(self, route):
        # Reuse the cache-only floor operation with the independent ignore threshold.
        return await self.request(route.request(),self.config.wallet_address or route.trade.wallet,
                                  operation="quote_minimum",minimum_usd=self.config.ignore_observed_buy_usd_micros)

    async def quote_minimum(self, route):
        return await self.request(route.request(),self.config.wallet_address or route.trade.wallet,operation='quote_minimum')

    async def quote_limit(self, route):
        return await self.request(route.request(),self.config.wallet_address or route.trade.wallet,operation="quote_limit")

    async def __call__(self, config, route, wallet):
        # A cold/replaced worker has no usable cache; never await startup for a buy.
        if (self.process is None or self.process.returncode is not None
                or self.worker_ready is not self.process or self.recovery_state.get('paused')):
            raise BuildError('buy-cache-miss')
        return await self.request({**route.request(),**buy_deadline(config,route)}, wallet)

    async def sell(self,config,request,wallet,amount):
        # The same warm worker owns account/ALT/blockhash caches; no Node cold start.
        return await self.request(request,wallet,sell_amount=amount)

    async def bootstrap(self):
        # A replacement child has no shared-account or blockhash cache.
        await self.start()
        process = self.process
        await self.request({"route":"prime","minSlot":0,"lookupTables":[],"primeAccounts":[]},
                           self.config.wallet_address,operation="bootstrap")
        if process is self.process:
            self.warmed_process = process

    def restore_warm_queue(self):
        self.shared_seen.clear()
        self.recent.clear()
        # Restore recently decoded Stonk configs, including SOL pairs, before
        # background route warmup. Older records without config safely skip.
        from types import SimpleNamespace
        rows=self.seen.store.rows('funding',
            "SELECT detail FROM launch_creates WHERE launchpad='stonk' AND status!='invalid' ORDER BY slot DESC LIMIT 128")
        for row in rows:
            self.observe_create(SimpleNamespace(**json.loads(row['detail'])),enqueue=False)
        for request, wallet in self.seen.recent_quotes():
            self.enqueue(request, wallet)

    async def warm(self):
        # Initialise the shared blockhash before any target is known.
        try:
            await self.bootstrap()
        except BuildError:
            self.notices.emit("blockhash warm deferred",{},key="blockhash-warm",interval=60)
        await self.import_creates()
        self.restore_warm_queue()
        # Start/load SDKs before the first qualifying signal.
        await self.start()
        while True:
            if self.recovery_state.get('paused'):
                await asyncio.sleep(1)
                continue
            # Recover even when no non-SOL tokens are queued. Previously the
            # next live buy could be the first request to load a replacement SDK.
            if not self.priority.active and (self.process is None or self.process.returncode is not None
                                             or self.warmed_process is not self.process):
                try:
                    await self.bootstrap()
                    self.restore_warm_queue()
                except BuildError:
                    self.notices.emit("blockhash warm deferred",{},key="blockhash-warm",interval=60)
                    await asyncio.sleep(1)
                continue
            if not self.priority.active and self.shared_queue:
                key,request=self.shared_queue.popitem(last=False)
                try:
                    await self.request(request,self.config.wallet_address,operation='shared_warm')
                    self.shared_seen.add(key)
                    if len(self.shared_seen)>512:self.shared_seen.clear()
                except BuildError:
                    self.notices.emit('shared config warm deferred',{},key='shared-warm',interval=60)
                continue
            if self.priority.active or not self.queue:
                await asyncio.sleep(0.2)
                continue
            _, (request, wallet) = self.queue.popitem(last=False)
            try:
                await self.request(request, self.config.wallet_address or wallet, warm=True, operation='quote_warm')
            except Exception as exc:
                reason = str(exc) if isinstance(exc, BuildError) else type(exc).__name__
                self.notices.emit('quote cache warm deferred', {'mint': request['mint'], 'reason': reason},
                                  key='cache-warm', interval=60)
            await asyncio.sleep(1)

    async def close(self):
        self.closed = True
        if self.process and self.process.returncode is None:
            self.process.kill()
        if self.reader:
            await self.reader
