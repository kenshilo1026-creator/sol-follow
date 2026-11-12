"""Compare retained buy timings and block ordering; no trading or DB writes."""
import argparse
import asyncio
import json
import math
from pathlib import Path
from statistics import median
import time
from collections import Counter
from chain_common.send_diagnostics import failure
from features.audit.dev_audit import connect, rows, decode_details

ROOT=Path(__file__).resolve().parents[2]


def report(data, hours=24, limit=20):
    since=time.time()-hours*3600
    with connect(data/'trading.sqlite3') as c:
        orders=rows(c,'orders',"side='buy' AND mode='live' AND created>=?",(since,),limit,'created DESC')
        for order in orders:
            order['sources']=rows(c,'order_sources','order_id=?',(order['id'],),20)
    output=[]
    with connect(data/'audit.sqlite3') as c:
        for order in orders:
            oid=order['id']
            earliest=order['created']-120
            decisions=decode_details(rows(c,'decisions',
                "time>=? AND CASE WHEN json_valid(detail) THEN json_extract(detail,'$.order')=? ELSE 0 END",(earliest,oid),100,'time DESC'))
            notices=decode_details(rows(c,'audit',
                "time>=? AND CASE WHEN json_valid(detail) THEN json_extract(detail,'$.order')=? ELSE 0 END",(earliest,oid),100,'time DESC'))
            sends=[r['detail'] for r in decisions if r['stage']=='execution' and r['outcome']=='submitted']
            sent=sends[0] if sends else {}
            landed=[r['detail'] for r in notices if r['kind'] in ('buy finalized','buy failed on chain')]
            end=landed[0] if landed else {}
            source=order['sources'][0] if len(order['sources'])==1 else {}
            feed=decode_details(rows(c,'decisions',"stage='feed' AND signature=?",(source.get('signature',''),),20,'time ASC'))
            arrivals=[r['detail'].get('received_at') for r in feed if r['detail'].get('phase')=='received']
            arrivals=[v for v in arrivals if type(v) in (int,float) and math.isfinite(v)]
            arrival=min(arrivals) if arrivals else None
            send=sent.get('send_diagnostics',{})
            item={'order':oid,'signature':order['signature'],'mint':order['mint'],'state':order['state'],'created':order['created'],
                  'source_signature':source.get('signature'),'source_slot':source.get('slot'),
                  'buy_slot':end.get('slot',end.get('chain_details',{}).get('slot')),
                  'buy_index':end.get('transaction_index'),'source_index':end.get('source_transaction_index'),
                  'winner':send.get('winner'),'send_mode':send.get('mode'),
                  'attempts':send.get('attempts',[]),'timing_ms':sent.get('timing_ms',{})}
            for key,field in [('receive_to_send_ms','submit_started_at'),('receive_to_ack_ms','submit_ack_at')]:
                value=sent.get(field)
                item[key]=round((value-arrival)*1000,3) if arrival is not None and type(value) in (int,float) and math.isfinite(value) else None
            start,ack=sent.get('submit_started_at'),sent.get('submit_ack_at')
            item['send_to_ack_ms']=round((ack-start)*1000,3) if all(type(v) in (int,float) and math.isfinite(v) for v in (start,ack)) else None
            output.append(item)
    return summarize(output)


def summarize(items):
    for item in items:
        a,b=item.get('source_slot'),item.get('buy_slot')
        item['slot_delta']=b-a if type(a) is int and type(b) is int else None
        x,y=item.get('source_index'),item.get('buy_index')
        item['same_slot_index_delta']=y-x if a is not None and a==b and type(x) is int and type(y) is int else None
    def stats(key):
        values=sorted(r[key] for r in items if type(r.get(key)) in (float,int) and math.isfinite(r[key]))
        return {'samples':len(values),'median':median(values) if values else None,
                'p90':values[max(0,math.ceil(len(values)*.9)-1)] if values else None}
    return {'orders':items,'summary':{k:stats(k) for k in ('receive_to_send_ms','send_to_ack_ms','receive_to_ack_ms','slot_delta')},
            'ack_winners':dict(Counter(r.get('winner') or 'unknown' for r in items)),
            'notes':['Unknown timing/order fields remain null. ACK is not landing time.',
                     'Index is zero-based within the whole block; index delta is not intervening token buys.',
                     'ACK winner does not prove which provider delivered the transaction to the leader.']}


async def resolve(result,rpc):
    """Explicit optional read-only RPCs, at most 20 orders and 40 distinct blocks."""
    items=result['orders'][:20]
    signed=[r for r in items if r['signature'] and r['buy_slot'] is None]
    if signed:
        try:
            statuses=await rpc.call('getSignatureStatuses',[[r['signature'] for r in signed],{'searchTransactionHistory':True}])
            values=statuses.get('value') if isinstance(statuses,dict) else None
            if not isinstance(values,list) or len(values)!=len(signed):raise ValueError('invalid-statuses')
            for item,status in zip(signed,values):
                if isinstance(status,dict) and status.get('confirmationStatus')=='finalized' and type(status.get('slot')) is int:
                    item['buy_slot']=status['slot']
        except Exception as exc:
            result.setdefault('lookup_failures',[]).append({'method':'getSignatureStatuses',**failure(exc)})
    slots={r[k] for r in items for k in ('source_slot','buy_slot') if type(r.get(k)) is int}
    blocks={}
    for slot in sorted(slots):
        try:
            block=await rpc.call('getBlock',[slot,{'commitment':'finalized','transactionDetails':'signatures',
                                                'rewards':False,'maxSupportedTransactionVersion':1}])
            signatures=block.get('signatures') if isinstance(block,dict) else None
            if not isinstance(signatures,list) or not all(isinstance(s,str) for s in signatures):
                raise ValueError('invalid-block')
            blocks[slot]={s:i for i,s in enumerate(signatures)}
        except Exception as exc:
            result.setdefault('lookup_failures',[]).append({'slot':slot,**failure(exc)})
    for item in items:
        for prefix,sig in [('source',item['source_signature']),('buy',item['signature'])]:
            slot=item[prefix+'_slot']
            if slot in blocks:item[prefix+'_index']=blocks[slot].get(sig)
    result.update(summarize(result['orders']))
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--hours',type=float,default=24)
    parser.add_argument('--limit',type=int,default=20)
    parser.add_argument('--data',type=Path,default=ROOT.parent/'data')
    parser.add_argument('--resolve',action='store_true',help='read finalized block signatures for at most 20 orders')
    args=parser.parse_args()
    if not math.isfinite(args.hours) or not 0<args.hours<=8760:parser.error('invalid hours')
    if not 1<=args.limit<=200:parser.error('limit must be 1..200')
    result=report(args.data,args.hours,args.limit)
    if args.resolve:
        async def run():
            import aiohttp
            from share_common.config import load
            from chain_common.rpc import Rpc,Priority
            from trade_execution.rpc import MAINNET
            cfg=load()
            async with aiohttp.ClientSession() as session:
                rpc=Rpc(session,cfg.execution_rpc_url,Priority(),timeout=5)
                try:
                    if await rpc.call('getGenesisHash',[])!=MAINNET:raise ValueError('wrong-chain')
                except Exception as exc:
                    result['lookup_failures']=[{'method':'getGenesisHash',**failure(exc)}]
                    return result
                return await resolve(result,rpc)
        result=asyncio.run(run())
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
