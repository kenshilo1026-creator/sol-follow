import json
import sqlite3
from contextlib import contextmanager
from dataclasses import replace
import pytest
from solders.keypair import Keypair
from chain_common.rpc import Priority
from tests.helpers import address,Notices
from tests.test_dev_create import launch,fund
from tests.test_pump_buy import setup_order,RPC
from features.strategy.dev_create import CreateSignals
from trade_execution.executor import Executor,MARKER


def test_create_reservation_commits_route_watch_and_marker_together(config,store,monkeypatch):
    _,tx,item=launch();fund(store,item)
    signals=CreateSignals(store,config,started=0)
    route=signals.prepare(item,tx,True)
    statements=[];original=store.db
    @contextmanager
    def traced(name):
        with original(name) as c:
            if name=='trading':c.set_trace_callback(statements.append)
            try:yield c
            finally:c.set_trace_callback(None)
    monkeypatch.setattr(store,'db',traced)
    oid=signals.reserve(route)
    assert sum(q=='COMMIT' for q in statements)==1
    assert store.order(oid)['reason']==MARKER
    assert json.loads(store.rows('trading','SELECT request FROM order_routes WHERE order_id=?',(oid,))[0]['request'])==route.request()
    assert store.rows('trading','SELECT dev FROM dev_sell_watches WHERE buy_id=?',(oid,))[0]['dev']==item.user


def test_route_write_failure_rolls_back_reservation_and_dedup(config,store):
    mint,pool=address(),address()
    with store.db('trading') as c:
        c.execute("CREATE TRIGGER fail_route BEFORE INSERT ON order_routes BEGIN SELECT RAISE(ABORT,'test'); END")
    with pytest.raises(sqlite3.IntegrityError):
        store.reserve(config,mint,pool,1,reason=MARKER,route_request={},dev_watch=(address(),1))
    assert store.rows('trading','SELECT * FROM orders WHERE mint=?',(mint,))==[]
    with store.db('trading') as c:c.execute('DROP TRIGGER fail_route')
    assert store.reserve(config,mint,pool,1,reason=MARKER,route_request={},dev_watch=(address(),1))


@pytest.mark.asyncio
async def test_prepared_order_skips_duplicate_route_write_but_journals_before_send(config,store,monkeypatch):
    key=Keypair()
    cfg,route,oid,builder=setup_order(replace(config,dry_run=False,wallet_keypair=key),store,key)
    with store.db('trading') as c:
        c.execute('INSERT INTO order_routes VALUES (?,?)',(oid,json.dumps(route.request())))
        c.execute('UPDATE orders SET reason=? WHERE id=?',(MARKER,oid))
    statements=[];original=store.db
    @contextmanager
    def traced(name):
        with original(name) as c:
            if name=='trading':c.set_trace_callback(statements.append)
            try:yield c
            finally:c.set_trace_callback(None)
    monkeypatch.setattr(store,'db',traced)
    rpc=RPC(store,oid)
    await Executor(cfg,store,rpc,Notices(),Priority(),builder).buy(oid,route)
    assert store.order(oid)['state']=='submitted'
    assert not any('INSERT OR IGNORE INTO order_routes' in q for q in statements)
    assert any("state='signed'" in q for q in statements)
    assert any('synchronous=FULL' in q for q in statements)
