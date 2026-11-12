"""One completed-buy summary from existing local metadata and the verified receipt."""
import json
import sqlite3


def units(amount,decimals):
    value=str(int(amount)).rjust(decimals+1,'0')
    if not decimals:return value
    return (value[:-decimals]+'.'+value[-decimals:]).rstrip('0').rstrip('.')


def context(store,row,tx,wallet,tokens):
    detail={'order':row['id'],'signature':row['signature'],'mint':row['mint'],
            'mode':row['mode'],'wallet':wallet,'tokens':tokens,
            'buy_sol':units(row['amount'],9),'slot':tx.slot,
            'transaction_url':'https://solscan.io/tx/'+row['signature']}
    index=tx.raw.get('transactionIndex')
    if type(index) is int and 0<=index<=2**31-1:detail['transaction_index']=index
    decimals={b.get('uiTokenAmount',{}).get('decimals')
              for phase in ('pre','post') for b in tx.meta.get(phase+'TokenBalances') or []
              if b.get('mint')==row['mint'] and b.get('owner')==wallet}
    if len(decimals)==1:
        places=next(iter(decimals))
        if type(places) is int and 0<=places<=255:
            detail['token_amount']=units(tokens,places)
    fee=tx.meta.get('fee')
    if type(fee) is int and fee>=0:detail['network_fee_sol']=units(fee,9)
    # Optional display metadata must not prevent recording a verified fill.
    try:
        routes=store.rows('trading','SELECT request FROM order_routes WHERE order_id=?',(row['id'],))
        request=json.loads(routes[0]['request']) if routes else {}
        hint=request.get('createHint',{}) if isinstance(request,dict) else {}
        index=hint.get('transactionIndex') if isinstance(hint,dict) else None
        if type(index) is int and 0<=index<=2**31-1:detail['source_transaction_index']=index
        if isinstance(request,dict) and request.get('buyCacheOnly') is True:
            detail['buy_cache_only']=True
        creates=store.rows('funding','SELECT detail FROM launch_creates WHERE mint=? ORDER BY slot DESC LIMIT 1',(row['mint'],))
        if creates:
            create=json.loads(creates[0]['detail'])
            if not isinstance(create,dict):create={}
            for key in ('name','symbol','launchpad'):
                if isinstance(create.get(key),str):detail[key]=create[key][:128]
            detail['dev']=create.get('user') or create.get('creator')
        sources=store.rows('trading','SELECT slot FROM order_sources WHERE order_id=?',(row['id'],))
        slots={r['slot'] for r in sources}
        if len(slots)==1:
            detail['source_slot']=next(iter(slots))
            detail['slot_delta']=tx.slot-detail['source_slot']
    except (ValueError,KeyError,TypeError,sqlite3.Error):
        pass
    return detail
