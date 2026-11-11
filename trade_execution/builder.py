"""JSON IPC to the pinned unsigned SDK builder; private keys stay in Python."""
import asyncio
from chain_common.public_rpc import sdk_event
from chain_common.rpc_diagnostics import rpc_details as safe_rpc_details
from chain_common.simulation_diagnostics import sanitize as safe_simulation_details
from chain_common.build_diagnostics import sanitize as safe_build_details
from contextlib import asynccontextmanager
import json
import math
import os
from pathlib import Path
import time
from weakref import WeakKeyDictionary


class BuildError(RuntimeError):
    def __init__(self, reason, retry_after=0, fee_details=None, rpc_details=None, simulation_details=None, build_diagnostics=None):
        super().__init__(reason)
        self.retry_after=retry_after
        self.fee_details={}
        self.rpc_details=safe_rpc_details(rpc_details)
        self.simulation_details=safe_simulation_details(simulation_details)
        self.build_diagnostics=safe_build_details(build_diagnostics)
        if reason in ('pool-fee-limit','total-fee-limit','token-tax-limit','quote-token-tax-limit') and isinstance(fee_details,dict):
            keys=('actualPpm','limitPpm')
            if all(isinstance(fee_details.get(k),str) and fee_details[k].isascii()
                   and fee_details[k].isdigit() and len(fee_details[k])<=7
                   and int(fee_details[k])<=1000000 for k in keys):
                self.fee_details={k:fee_details[k] for k in keys}


class JupiterGate:
    """Shared by service workers, across their short-lived Node subprocesses."""
    def __init__(self):
        self.lock=asyncio.Lock()
        self.ready=0.0

    @asynccontextmanager
    async def slot(self):
        async with self.lock:
            # Never queue a stale trade through a long provider cooldown.
            delay=self.ready-time.monotonic()
            if delay>2:
                raise BuildError('jupiter-rate-limited',retry_after=delay)
            if delay>0:
                await asyncio.sleep(delay)
            cooldown=2.0
            try:
                yield
            except BuildError as exc:
                cooldown=max(cooldown,exc.retry_after)
                raise
            finally:
                # Completion-to-start spacing is conservative: actual API
                # requests are at least two seconds apart, even if RPC work
                # before the HTTP request takes a variable amount of time.
                self.ready=time.monotonic()+cooldown


_jupiter_gates=WeakKeyDictionary()


async def build(config, route, wallet):
    if route.kind in ('sol_to_stonk_curve','sol_to_pump_curve'):
        loop=asyncio.get_running_loop()
        gate=_jupiter_gates.setdefault(loop,JupiterGate())
        async with gate.slot():
            return await _build(config,route,wallet)
    return await _build(config,route,wallet)


async def build_sell(config,request,wallet,amount):
    from types import SimpleNamespace
    return await _build(config,SimpleNamespace(request=lambda:request),wallet,sell_amount=amount)


async def spot_index(config,request,wallet,amount):
    from types import SimpleNamespace
    return await _build(config,SimpleNamespace(request=lambda:{**request,'spotOnly':True}),wallet,sell_amount=1)


async def quote_sell(config,request,wallet,amount):
    from types import SimpleNamespace
    return await _build(config,SimpleNamespace(request=lambda:{**request,'quoteOnly':True}),wallet,sell_amount=amount)


async def build_sweep(config,request,wallet,amount):
    from types import SimpleNamespace
    return await _build(config,SimpleNamespace(request=lambda:request),wallet,sell_amount=amount,side='sweep')


async def _build(config, route, wallet, *, sell_amount=None,side='sell'):
    payload=payload_for(config,route.request(),wallet)
    payload['buyCacheOnly']=sell_amount is None and not payload.get('side')
    if sell_amount is None and hasattr(route,'trade'):
        payload.update(buy_deadline(config,route))
    if sell_amount is not None:
        payload.update(side=side,amount=str(sell_amount),
                       commitment=config.hotlist_commitment if route.request().get('fastExit') else 'confirmed')
    process=await asyncio.create_subprocess_exec(
        'node', str(Path(__file__).parent/'sdk'/'build.cjs'),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        cwd=config.root, env=child_environment())
    async def stderr_events():
        while line:=await process.stderr.readline():
            try:
                sdk_event(json.loads(line))
            except (ValueError,UnicodeError):
                pass  # SDK diagnostic text can contain endpoint credentials.
    async def collect():
        process.stdin.write(json.dumps(payload).encode())
        await process.stdin.drain()
        process.stdin.close()
        stdout,_,_=await asyncio.gather(process.stdout.read(),stderr_events(),process.wait())
        return stdout
    try:
        stdout=await asyncio.wait_for(collect(),timeout=30)
    except BaseException:
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    if not stdout or len(stdout)>100000:
        raise BuildError('route-builder-failed')
    result=json.loads(stdout)
    result_or_error(result)
    if process.returncode:
        raise BuildError('route-builder-failed')
    return result


def child_environment():
    return {k:v for k,v in os.environ.items()
            if not k.startswith(('SOL_','TELEGRAM_','ALCHEMY_','JUPITER_')) and k!='NODE_OPTIONS'}


def buy_deadline(config,route):
    return {'buySignalExpiresAtMs':int((route.trade.time+config.signal_age)*1000)}


def payload_for(config, request, wallet):
    return {**request, 'rpc':config.execution_rpc_url, 'rpcFallback':config.execution_fallback_url,
            'rpcCooldownDir':str((config.data / 'rpc-cooldowns').resolve()),
            'rpcHedgeMs':config.execution_hedge_ms, 'rpcTimeoutMs':int(config.execution_timeout*1000), 'ws':config.execution_ws_url, 'wallet':wallet,
            'amount':str(config.buy_amount), 'slippagePercent':format(config.slippage_percent,'f'),
            'priorityFeeLamports':str(config.priority_fee_lamports), 'localCreateEnabled':config.local_create_build,
            'buySkipSimulation':config.buy_skip_simulation and not config.dry_run,
            'buyComputeUnits':config.buy_compute_units,
            'minLiquidity':str(config.min_liquidity),'commitment':config.hotlist_commitment,
            'risk':{'quoteTokenTaxBps':config.max_quote_token_tax_bps,'tokenTaxBps':config.max_token_tax_bps,'impactBps':config.max_price_impact_bps}}


def result_or_error(result):
    if result.get('error'):
        # Never echo RPC/provider/SDK exception text, which can contain the URL.
        reason=result['error']
        delay=result.get('retryAfter',60) if reason=='jupiter-rate-limited' else 0
        if not isinstance(delay,(int,float)) or not math.isfinite(delay) or delay<0:
            delay=60
        raise BuildError(reason if isinstance(reason,str) and len(reason)<80 and all(c.islower() or c=='-' for c in reason)
                         else 'route-build-or-simulation-rejected',retry_after=delay,fee_details=result.get('feeDetails'),
                         rpc_details=result.get('rpcDetails'),simulation_details=result.get('simulationDetails'),build_diagnostics=result.get('buildDiagnostics'))
