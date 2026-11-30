import asyncio
import pytest
from features.funding.rpc import FundingRpc
from features.funding.read_reuse import ReadReuse
from chain_common.rpc import RpcError
from tests.test_funding_rpc_recovery import parsed, Client


@pytest.mark.asyncio
async def test_parallel_history_queries_merge_but_pages_are_not_cached():
    started, release = asyncio.Event(), asyncio.Event()
    class Provider:
        calls = 0
        async def call(self, method, params):
            self.calls += 1
            started.set()
            await release.wait()
            return [{'signature':'fund','slot':1000,'err':None}]
    provider=Provider(); reader=FundingRpc(provider)
    params=['wallet',{'limit':11,'minContextSlot':1000,'commitment':'confirmed'}]
    a=asyncio.create_task(reader.call('getSignaturesForAddress',params))
    await started.wait()
    b=asyncio.create_task(reader.call('getSignaturesForAddress',params))
    await asyncio.sleep(0); release.set()
    first,second=await asyncio.gather(a,b)
    first.clear(); assert len(second)==1
    assert provider.calls==1 and reader.snapshot()['read_reuse']['joined']==1
    await reader.call('getSignaturesForAddress',params)
    assert provider.calls==2


@pytest.mark.asyncio
async def test_receipt_reuse_expires_and_separates_commitment_and_copies():
    now=[0]; value=parsed(); provider=Client(value,value,value)
    reader=FundingRpc(provider,clock=lambda:now[0])
    first=await reader.transaction('fund'); first['slot']=0
    assert (await reader.transaction('fund'))['slot']==1000
    await reader.transaction('fund','finalized')
    assert len(provider.calls)==2
    now[0]=10; await reader.transaction('fund')
    assert len(provider.calls)==3


@pytest.mark.asyncio
async def test_unavailable_is_not_negative_cached():
    provider=Client(None,parsed()); reader=FundingRpc(provider)
    with pytest.raises(RpcError):await reader.transaction('fund')
    assert (await reader.transaction('fund'))['slot']==1000
    assert len(provider.calls)==2


@pytest.mark.asyncio
async def test_cancelled_waiter_leaves_shared_request_running():
    reuse=ReadReuse(); started, release=asyncio.Event(),asyncio.Event()
    async def fetch():
        started.set();await release.wait();return []
    a=asyncio.create_task(reuse.call('getSignaturesForAddress',['wallet'],fetch))
    await started.wait()
    b=asyncio.create_task(reuse.call('getSignaturesForAddress',['wallet'],fetch))
    await asyncio.sleep(0);a.cancel()
    with pytest.raises(asyncio.CancelledError):await a
    release.set();assert await b==[]
    assert reuse.stats['started']==1 and not reuse.flights


@pytest.mark.asyncio
async def test_different_slot_barriers_do_not_merge():
    reuse=ReadReuse(); release=asyncio.Event()
    async def fetch():await release.wait();return []
    tasks=[asyncio.create_task(reuse.call('getSignaturesForAddress',
            ['wallet',{'minContextSlot':slot}],fetch)) for slot in (100,101)]
    await asyncio.sleep(0);release.set();await asyncio.gather(*tasks)
    assert reuse.stats['started']==2 and reuse.stats['joined']==0


@pytest.mark.asyncio
async def test_receipt_memory_bound_and_all_waiters_cancel():
    reuse=ReadReuse(max_entries=1,max_bytes=1024)
    for sig in ('a','b'):
        await reuse.call('getTransaction',[sig,{'commitment':'confirmed'}],lambda:asyncio.sleep(0,result={'slot':1}))
    assert len(reuse.entries)==1 and reuse.bytes<=1024
    started=asyncio.Event()
    async def fetch():started.set();await asyncio.Event().wait()
    a=asyncio.create_task(reuse.call('getSignaturesForAddress',['wallet'],fetch))
    await started.wait();a.cancel()
    with pytest.raises(asyncio.CancelledError):await a
    assert not reuse.flights


def test_health_exposes_saved_requests():
    from share_common.notify import health_log
    stats={'joined':3,'receipt_hits':4,'started':5}
    assert health_log({'funding_check_rpc':{'read_reuse':stats}})['funding_read_reuse']=={'funding_check_rpc':stats}
