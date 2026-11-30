"""Simulate, durably sign, submit once, then reconcile by signature."""
import asyncio
import base64
import json
import time
from features.audit.writer import trade_record
from solders.transaction import VersionedTransaction
from chain_common.transaction import Tx
from trade_execution.builder import build
from trade_execution.simulation import reusable as reusable_simulation, valid_skip
from features.funding.processed import Processed
from features.strategy.dev_holdings import permitted as dev_permitted
from features.strategy.create_dev_gate import permitted as create_permitted
from trade_execution.native import decode_native
from features.notifications.buy_failures import context as buy_context, reason as failure_reason, fee_context
from features.notifications.buy_success import context as buy_success_context

MARKER = 'atomic-pump-buy-v1'


class Executor:
    def __init__(self, config, store, rpc, notices, priority, builder=build, reconcile_rpc=None):
        self.config,self.store,self.rpc,self.notices,self.priority=config,store,rpc,notices,priority
        self.builder=builder
        from features.strategy.token_quality import TokenQuality
        self.token_quality=TokenQuality(config.metadata_timeout_ms)
        self.reconcile_rpc=reconcile_rpc or rpc

    def rejection(self, route, oid=None):
        allowed=(create_permitted(self.store,route,self.config.max_dev_holding_tokens) if route.trade.side=='create'
                 else dev_permitted(self.store,route.trade.mint,self.config.max_dev_holding_tokens))
        if not allowed:return 'dev-entry-not-permitted'
        proofs=Processed(self.store)
        processed=self.config.hotlist_commitment=='processed'
        trigger=proofs.row(route.trade.signature) if processed else None
        if processed:
            if route.trade.side=='create':
                # Confirmation upgrades live evidence; it must not cancel an
                # already prepared processed create while the builder runs.
                if not proofs.create_usable(route.trade.signature,route.trade.slot):
                    return 'source-proof-unusable'
            elif not proofs.create_backup(route.trade.signature,route.trade.slot) and (not trigger or trigger['state']!='pending'):
                return 'source-proof-not-pending'
        age=time.time()-route.trade.time
        if age<0:return 'signal-time-in-future'
        if age>self.config.signal_age:return 'signal-expired'
        if oid is not None and not proofs.order_usable(oid,require_processed=processed):
            return 'order-source-unusable'
        return None

    def fresh(self, route, oid=None):
        return self.rejection(route,oid) is None

    async def buy(self, oid, route):
        entered=time.monotonic()
        row=self.store.order(oid)
        if row['state']!='reserved' or row['mode']!=self.config.mode:
            return
        # Create reservation already saved the route/watch/marker atomically.
        # Older and non-create callers retain the initialization path.
        prepared=(row['reason']==MARKER and self.store.rows('trading',
                  'SELECT 1 FROM order_routes WHERE order_id=?',(oid,)))
        if not prepared:
            with self.store.db('trading') as c:
                c.execute('BEGIN IMMEDIATE')
                c.execute('INSERT OR IGNORE INTO order_routes VALUES (?,?)',(oid,json.dumps(route.request())))
                c.execute('UPDATE orders SET reason=?,updated=? WHERE id=?',(MARKER,time.time(),oid))
                c.commit()
        began=time.monotonic()
        timings={'initialize_ms':round((began-entered)*1000,3)}
        simulation_source=None
        builder_timing=None
        build_diagnostics={}
        def mark(name):timings[name]=round((time.monotonic()-began)*1000,3)
        def require_fresh():
            reason=self.rejection(route,oid)
            if reason:raise ValueError(reason)
        quality_task=None
        signed=False
        stage='precheck'
        signature=None
        submit_started_at=submit_ack_at=None
        send_diagnostics={}
        self.priority.active+=1
        try:
            if self.store.rows('trading',"SELECT 1 FROM positions WHERE mint=? AND mode=? AND amount!='0'",(row['mint'],row['mode'])):
                raise ValueError('position-already-exists')
            require_fresh()
            mark('precheck_ms')
            # A dry run may simulate with the observed funded address when no
            # local public wallet is configured. It never reads that wallet's key.
            wallet=self.config.wallet_address or route.trade.wallet
            if hasattr(self.builder,"set_priority") and not getattr(self.builder,'priority_with_request',False):
                await self.builder.set_priority(self.priority.active)
            if self.config.require_social_link:
                uri=getattr(route,'metadata_uri','')
                quality_task=self.token_quality.take(route.trade.event,uri,route.trade.time+self.config.signal_age-.15)
            stage='build'
            result=await self.builder(self.config,route,wallet)
            builder_timing=result.get('buildTiming')
            from chain_common.build_diagnostics import sanitize as safe_build_details
            build_diagnostics=safe_build_details(result.get('buildDiagnostics'))
            mark('built_ms')
            if quality_task is not None:
                stage='quality'
                # Snapshot at build completion: metadata never delays signing.
                if quality_task.done() and not quality_task.cancelled():
                    try:quality=quality_task.result()
                    except Exception:quality={'reason':'token-metadata-unavailable','social_present':None,'image_present':None}
                else:
                    quality_task.cancel()
                    quality={'reason':'token-metadata-not-ready','social_present':None,'image_present':None}
                blocked=quality['reason']=='token-social-link-missing'
                outcome='blocked' if blocked else ('allowed' if quality['reason']=='token-social-link-found' else 'bypassed')
                quality={**quality,'allowed':not blocked,'outcome':outcome}
                mark('quality_checked_ms')
                trade_record(self.store,route.trade,'token-quality',outcome,quality['reason'],quality)
                if blocked:raise ValueError(quality['reason'])
                stage='build'
            require_fresh()
            wire=base64.b64decode(result['transaction'],validate=True)
            tx=VersionedTransaction.from_bytes(wire)
            if (len(wire)>1232 or tx.message.header.num_required_signatures!=1
                or str(tx.message.account_keys[0])!=wallet or result['wallet']!=wallet
                or result['mint']!=row['mint'] or int(result['amount'])!=int(row['amount'])
                or not 0<int(result['minOut'])<=int(result['quotedOut'])):
                raise ValueError('invalid-built-transaction')
            # The routed buy spends quoteIn on the final token leg, not its SOL budget.
            quote_input=int(result['quoteIn'])
            if quote_input<=0:raise ValueError('invalid-entry-quote')
            with self.store.db('trading') as c:
                c.execute('BEGIN IMMEDIATE')
                c.execute('UPDATE orders SET min_out=?,quoted_out=?,updated=? WHERE id=?',
                          (result['minOut'],result['quotedOut'],time.time(),oid))
                if result.get('buyCacheOnly') is True:
                    c.execute("UPDATE order_routes SET request=json_set(request,'$.buyCacheOnly',json('true')) WHERE order_id=?",(oid,))
                c.execute('INSERT OR REPLACE INTO buy_quote_inputs VALUES (?,?,?)',
                          (oid,route.quote_mint,str(quote_input)))
                c.commit()
            stage='simulate'
            if result.get('simulationSkipped') is not None:
                if (self.config.dry_run or not self.config.buy_skip_simulation
                    or not valid_skip(result,tx,units=self.config.buy_compute_units,
                                      priority_fee_lamports=self.config.priority_fee_lamports)):
                    raise ValueError('invalid-simulation-skip')
                simulation_source='skipped-cache-only-buy'
                mark('simulation_skipped_ms')
            elif reusable_simulation(result,tx,slot=route.trade.slot,commitment=self.config.hotlist_commitment,
                                   priority_fee_lamports=self.config.priority_fee_lamports):
                simulation_source='sdk-reused'
            else:
                simulation_source='python-fallback'
                simulation=await self.rpc.call('simulateTransaction',[result['transaction'],
                    {'encoding':'base64','sigVerify':False,'commitment':self.config.hotlist_commitment,'minContextSlot':route.trade.slot}])
                if simulation['value']['err'] is not None:
                    from trade_execution.builder import BuildError
                    from chain_common.simulation_diagnostics import from_response
                    raise BuildError('simulation-rejected',simulation_details=from_response(simulation))
            if simulation_source!='skipped-cache-only-buy':mark('simulated_ms')
            require_fresh()
            # Dev watches are registered locally before build. Subscription
            # ACKs and reconnect catch-up never gate signing or submission.
            timings['monitor_wait_ms']=0.0
            if self.config.dry_run:
                with self.store.db('trading') as c:
                    c.execute('BEGIN IMMEDIATE')
                    c.execute("UPDATE orders SET state='dry-simulated',updated=? WHERE id=?",(time.time(),oid))
                    c.execute("UPDATE signals SET state='dry-simulated' WHERE order_id=?",(oid,))
                    c.commit()
                trade_record(self.store,route.trade,'execution','dry-run','simulation-passed',{'order':oid,'timing_ms':timings,'simulation_source':simulation_source,'build_diagnostics':build_diagnostics})
                self.notices.emit('buy dry simulation passed',{'order':oid,'mint':row['mint'],
                    'min_out':result['minOut'],'quote_spend':result['quoteIn'],'simulation_wallet':wallet},alert=True)
                return
            # The dotenv keypair stays in Python. No key material goes through Node,
            # provider request bodies, logs or the database.
            stage='sign'
            keypair=self.config.wallet_keypair
            if keypair is None:
                raise ValueError('wallet-private-key-required')
            if str(keypair.pubkey())!=wallet:
                raise ValueError('wallet-keypair-mismatch')
            require_fresh()
            tx=VersionedTransaction(tx.message,[keypair])
            raw=base64.b64encode(bytes(tx)).decode()
            signature=str(tx.signatures[0])
            mark('signature_ready_ms')
            journal_started=time.monotonic()
            # FULL durability before sending, including crash between send and
            # response. An ambiguous send never releases the mint reservation.
            with self.store.db('trading') as c:
                c.execute('PRAGMA synchronous=FULL')
                c.execute('BEGIN IMMEDIATE')
                c.execute("UPDATE orders SET state='signed',raw=?,signature=?,last_height=?,updated=? WHERE id=?",
                          (raw,signature,int(result['lastHeight']),time.time(),oid))
                c.commit()
            timings['signed_journal_ms']=round((time.monotonic()-journal_started)*1000,3)
            signed=True
            mark('signed_ms')
            require_fresh()
            stage='submit'
            mark('submit_started_ms')
            submit_started_at=time.time()
            # Preflight stays disabled for either a checked simulation or an
            # explicitly configured cache-only buy. Freshness/durability still gate submission.
            send_params=[raw,{'encoding':'base64','skipPreflight':True,
                'preflightCommitment':self.config.hotlist_commitment,'maxRetries':0,'minContextSlot':route.trade.slot}]
            if hasattr(self.rpc,'send_transaction'):
                response=await self.rpc.send_transaction(send_params,send_diagnostics)
            else:response=await self.rpc.call('sendTransaction',send_params)
            submit_ack_at=time.time()
            mark('submit_ack_ms')
            if response!=signature:
                raise ValueError('send-signature-mismatch')
            self.store.update_order(oid,state='submitted')
            trade_record(self.store,route.trade,'execution','submitted','submitted',{'order':oid,'buy_signature':signature,'timing_ms':timings,
                          'simulation_source':simulation_source,'builder_timing':builder_timing,'build_diagnostics':build_diagnostics,'skip_preflight':True,
                          'send_diagnostics':send_diagnostics,
                          'submit_started_at':submit_started_at,'submit_ack_at':submit_ack_at})
            self.notices.emit('buy submitted',{'order':oid,'signature':signature,'mint':row['mint']})
            if hasattr(self,'dev_exit'):self.dev_exit.wake.set()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            mark('failed_ms')
            fees=fee_context(exc,self.config)
            rpc_detail=getattr(exc,'rpc_details',{})
            diagnostics={'rpc_details':rpc_detail} if rpc_detail else {}
            if getattr(exc,'builder_details',None):diagnostics['builder_diagnostics']=exc.builder_details
            if getattr(exc,'build_diagnostics',None):build_diagnostics=exc.build_diagnostics
            if build_diagnostics.get('exception'):diagnostics['sdk_exception']=build_diagnostics['exception']
            if getattr(exc,'simulation_details',None):diagnostics['simulation_details']=exc.simulation_details
            if signed:
                self.store.update_order(oid,state='unknown')
            else:
                self.fail_buy(oid,failure_reason(exc))
            trade_record(self.store,route.trade,'execution','unknown' if signed else 'failed',failure_reason(exc),
                         {'order':oid,'execution_stage':stage,'signed':signed,'buy_signature':signature,'timing_ms':timings,
                          'send_diagnostics':send_diagnostics,
                          'simulation_source':simulation_source,'builder_timing':builder_timing,'build_diagnostics':build_diagnostics,
                          'submit_started_at':submit_started_at,'submit_ack_at':submit_ack_at,
                          'signal_age_s':time.time()-route.trade.time,'signal_max_age_s':self.config.signal_age,
                          'source_proof':Processed(self.store).row(route.trade.signature),**fees,**diagnostics})
            self.notices.emit('buy deferred' if signed else 'buy rejected',
                {'order':oid,**buy_context(self.config,route),'stage':stage,'reason':failure_reason(exc),
                 'type':type(exc).__name__,'signed':signed,'signature':signature,
                 'outcome':'unknown' if signed else 'not-submitted',**fees,**diagnostics},alert=True)
        finally:
            if quality_task is not None:
                if not quality_task.done():quality_task.cancel()
                await asyncio.gather(quality_task,return_exceptions=True)
            self.priority.active-=1
            if hasattr(self.builder,"set_priority"):
                try:
                    await self.builder.set_priority(self.priority.active)
                except Exception:
                    self.notices.emit("builder priority sync deferred",{},key="builder-priority")

    def fail_buy(self,oid,reason):
        self.store.fail_order(oid,reason)
        monitor=getattr(self,'dev_sell',None)
        if monitor is not None:monitor.unregister(oid)

    def recover_unsigned(self):
        # An interrupted build has no signed bytes to broadcast. Never turn an
        # old reservation into a fresh buy after a process restart.
        for row in self.store.rows('trading',"SELECT id,mint,mode FROM orders WHERE state='reserved' AND reason=?",(MARKER,)):
            self.fail_buy(row['id'],'interrupted-before-signing')
            self.notices.emit('buy rejected',{'order':row['id'],'mint':row['mint'],'mode':row['mode'],
                'stage':'recovery','reason':'interrupted-before-signing','outcome':'not-submitted'},alert=True)

    async def reconcile_once(self):
        rows=self.store.rows('trading',"SELECT * FROM orders WHERE reason=? AND mode='live' "
            "AND state IN ('signed','submitted','unknown','confirmed')",(MARKER,))
        if not rows:
            return
        result=await self.reconcile_rpc.call('getSignatureStatuses',[[r['signature'] for r in rows],{'searchTransactionHistory':True}])
        for row,status in zip(rows,result['value']):
            if status and status.get('confirmationStatus')=='finalized':
                if status.get('err') is not None:
                    from features.notifications.chain_failures import finalized_failure
                    failure=await finalized_failure(self.reconcile_rpc,row['signature'],status)
                    self.fail_buy(row['id'],failure['reason'])
                    self.notices.emit('buy failed on chain',{'order':row['id'],'mint':row['mint'],'mode':row['mode'],'signature':row['signature'],
                        'stage':'finalized',**failure,'outcome':'failed'},alert=True)
                    continue
                raw=await self.reconcile_rpc.transaction(row['signature'],commitment='finalized')
                if raw is None:
                    continue
                tx=Tx(raw)
                signed=VersionedTransaction.from_bytes(base64.b64decode(row['raw']))
                wallet=str(signed.message.account_keys[0])
                if tx.signature!=row['signature'] or wallet not in tx.signers:
                    raise ValueError('fill-transaction-mismatch')
                tokens=tx.owner_tokens('post',wallet,row['mint'])-tx.owner_tokens('pre',wallet,row['mint'])
                if tokens<int(row['min_out']):
                    self.notices.emit('buy fill requires review',{'order':row['id'],'mint':row['mint'],'signature':row['signature'],
                        'stage':'reconcile','reason':'received-below-min-out'},alert=True,key='fill-review:'+row['id'])
                    continue
                native=[r for r in decode_native(tx) if r.trade.wallet==wallet and r.trade.mint==row['mint']]
                quote=native[0].trade.quote if len(native)==1 else int(row['amount'])
                completed=buy_success_context(self.store,row,tx,wallet,tokens)
                if self.store.fill(row['id'],tokens,quote):
                    self.notices.emit('buy finalized',completed,alert=True)
                if hasattr(self,'holder_check'):self.holder_check.arm(row,tx.slot)
            elif status and status.get('err') is None and status.get('confirmationStatus')=='confirmed':
                self.store.update_order(row['id'],state='confirmed')
                if hasattr(self,'holder_check'):self.holder_check.arm(row,status.get('slot'))
            elif not status:
                # A pruned/lagging RPC is not proof a buy never landed. Keep the
                # signature and permanent reservation; do not re-sign/rebuy.
                height=await self.reconcile_rpc.call('getBlockHeight',[{'commitment':'finalized'}])
                if height>row['last_height']:
                    self.store.update_order(row['id'],state='unknown')
                    self.notices.emit('buy status unknown after expiry; reservation retained',
                        {'order':row['id'],'mint':row['mint'],'signature':row['signature'],
                         'stage':'reconcile','reason':'status-unknown-after-expiry','outcome':'unknown'},alert=True,key='buy-unknown:'+row['id'],interval=1800)

    async def reconcile(self):
        while True:
            try:
                await self.reconcile_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.notices.emit('buy reconciliation deferred',{'type':type(exc).__name__},alert=True,key='buy-reconcile')
            await asyncio.sleep(2)
