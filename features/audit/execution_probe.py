"""One-shot read-only probe of configured send endpoints; never broadcasts."""
import asyncio
import json
import time
from urllib.parse import urlsplit
import aiohttp
from chain_common.rpc import Rpc, Priority
from chain_common.endpoint_cooldown import EndpointCooldowns
from chain_common.send_diagnostics import failure
from trade_execution.rpc import MAINNET


async def probe(config):
    deadlines=EndpointCooldowns(config.data/'rpc-cooldowns')
    urls=[('primary',config.execution_rpc_url),('fallback',config.execution_fallback_url)]
    async with aiohttp.ClientSession() as session:
        async def check(name,url):
            if not url:return {'provider':name,'configured':False}
            # Inspect markers without pruning/creating service cooldown files.
            stamps=[int(p.stem) for p in deadlines.folder(url).glob('*.limit') if p.stem.isdecimal()]
            remaining=max(0,max(stamps,default=0)-time.time()*1000)
            result={'provider':name,'configured':True,'host':urlsplit(url).hostname,
                    'cooldown_remaining_ms':round(remaining)}
            started=time.monotonic()
            rpc=Rpc(session,url,Priority({url:time.monotonic()+remaining/1000}),timeout=3)
            try:
                genesis=await rpc.call('getGenesisHash',[])
                if genesis!=MAINNET:
                    result.update(outcome='unavailable',reason='execution-wrong-chain')
                else:
                    slot=await rpc.call('getSlot',[{'commitment':'processed'}])
                    if type(slot) is not int or slot<0:
                        result.update(outcome='unavailable',reason='execution-result-unavailable')
                    else:result.update(outcome='read-probe-ok',slot=slot)
            except Exception as exc:result.update(outcome='unavailable',**failure(exc))
            result['elapsed_ms']=round((time.monotonic()-started)*1000,3)
            return result
        return {'parallel':config.execution_send_parallel,'same_endpoint':bool(urls[1][1] and urls[0][1]==urls[1][1]),
                'providers':await asyncio.gather(*(check(*row) for row in urls)),
                'note':'Read-only probe. Success does not prove sendTransaction acceptance or landing speed.'}


def main():
    from share_common.config import load
    print(json.dumps(asyncio.run(probe(load())),ensure_ascii=False,indent=2))


if __name__=='__main__':main()
