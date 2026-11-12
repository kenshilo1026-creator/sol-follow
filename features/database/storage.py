"""Independent WAL databases. No network operation occurs inside a transaction."""
from contextlib import contextmanager
from collections import OrderedDict
import asyncio
import json
from pathlib import Path
import sqlite3
import threading
import time
import uuid
from features.audit.writer import SCHEMA as DECISION_SCHEMA
from features.funding.lineage import (SCHEMA as LINEAGE_SCHEMA, blocked as lineage_blocked,
                                      consume as consume_lineage, invalidate as invalidate_lineage)
from features.strategy.dev_holdings import row_permitted as dev_row_permitted

FUNDING_SCHEMA = '''
CREATE TABLE IF NOT EXISTS hotlist_removals(wallet TEXT PRIMARY KEY, slot INTEGER NOT NULL,
 signature TEXT NOT NULL, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS funding_activity_checks(event TEXT PRIMARY KEY, updated REAL NOT NULL,
 expires INTEGER NOT NULL, detail TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS funding_activity_expiry ON funding_activity_checks(expires);
CREATE TABLE IF NOT EXISTS processed_signals(signature TEXT PRIMARY KEY, slot INTEGER NOT NULL,
 seen REAL NOT NULL, live INTEGER NOT NULL, state TEXT NOT NULL, due REAL NOT NULL, reason TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS processed_due ON processed_signals(state,due);
CREATE TABLE IF NOT EXISTS dead_slots(slot INTEGER PRIMARY KEY, time REAL NOT NULL);
CREATE TABLE IF NOT EXISTS seen_non_sol(mint TEXT PRIMARY KEY, request TEXT NOT NULL,
 wallet TEXT NOT NULL, seen REAL NOT NULL);
CREATE INDEX IF NOT EXISTS seen_non_sol_recent ON seen_non_sol(seen);
CREATE TABLE IF NOT EXISTS seen_quote_mints(mint TEXT PRIMARY KEY, program TEXT NOT NULL, seen REAL NOT NULL);
CREATE TABLE IF NOT EXISTS quote_recipes(mint TEXT PRIMARY KEY, recipe TEXT NOT NULL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS funding(event TEXT PRIMARY KEY, signature TEXT, wallet TEXT,
 source TEXT, provider TEXT, amount TEXT, slot INTEGER, time INTEGER, expires INTEGER);
CREATE INDEX IF NOT EXISTS funding_wallet_time ON funding(wallet,time);
CREATE INDEX IF NOT EXISTS funding_expiry ON funding(expires);
CREATE TABLE IF NOT EXISTS hotlist(wallet TEXT PRIMARY KEY, event TEXT, slot INTEGER,
 time INTEGER, expires INTEGER, revision INTEGER);
CREATE INDEX IF NOT EXISTS hotlist_expiry ON hotlist(expires);
CREATE TABLE IF NOT EXISTS jobs(signature TEXT PRIMARY KEY, state TEXT, first_seen REAL,
 due REAL, attempts INTEGER DEFAULT 0, reason TEXT DEFAULT '', slot INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS jobs_due ON jobs(state,due);
CREATE TABLE IF NOT EXISTS cursors(address TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS chain_checks(signature TEXT PRIMARY KEY, slot INTEGER, time INTEGER);
CREATE TABLE IF NOT EXISTS launch_creates(event TEXT PRIMARY KEY, signature TEXT, mint TEXT,
 creator TEXT, user TEXT, launchpad TEXT, quote_mint TEXT, slot INTEGER, time INTEGER,
 status TEXT NOT NULL DEFAULT 'confirmed', detail TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS launch_creates_signature ON launch_creates(signature);
CREATE INDEX IF NOT EXISTS launch_creates_time ON launch_creates(time);
CREATE INDEX IF NOT EXISTS launch_creates_user_slot ON launch_creates(user,slot);
CREATE TABLE IF NOT EXISTS stream_payloads(signature TEXT PRIMARY KEY REFERENCES jobs(signature) ON DELETE CASCADE,
 raw TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS stream_state(name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS dry_create_alerts(event TEXT PRIMARY KEY, queued REAL NOT NULL);
CREATE INDEX IF NOT EXISTS dry_create_alerts_queued ON dry_create_alerts(queued);
CREATE TABLE IF NOT EXISTS block_times(slot INTEGER PRIMARY KEY, time INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS history_requests(address TEXT PRIMARY KEY, due REAL NOT NULL,
 revision INTEGER NOT NULL DEFAULT 1, attempts INTEGER NOT NULL DEFAULT 0);
'''
TRADING_SCHEMA = '''
CREATE TABLE IF NOT EXISTS holder_checks(buy_id TEXT PRIMARY KEY, due REAL NOT NULL,
 min_slot INTEGER NOT NULL, minimum INTEGER NOT NULL, state TEXT NOT NULL, updated REAL NOT NULL, detail TEXT NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS holder_checks_due ON holder_checks(state,due);
CREATE TABLE IF NOT EXISTS processed_buy_fills(order_id TEXT PRIMARY KEY, signature TEXT NOT NULL,
 slot INTEGER NOT NULL, amount TEXT NOT NULL, observed REAL NOT NULL);
CREATE TABLE IF NOT EXISTS dev_sell_watches(buy_id TEXT PRIMARY KEY,dev TEXT NOT NULL,create_slot INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS dev_sell_events(signature TEXT NOT NULL,buy_id TEXT NOT NULL,
 slot INTEGER NOT NULL,state TEXT NOT NULL DEFAULT 'pending',due REAL NOT NULL,
 first_seen REAL NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,reason TEXT NOT NULL DEFAULT '',
 PRIMARY KEY(signature,buy_id));
CREATE INDEX IF NOT EXISTS dev_sell_due ON dev_sell_events(state,due);

CREATE TABLE IF NOT EXISTS position_market_indexes(order_id TEXT PRIMARY KEY, mint TEXT NOT NULL,
 mode TEXT NOT NULL, quote_mint TEXT NOT NULL, entry_index TEXT NOT NULL, peak_index TEXT NOT NULL,
 last_index TEXT, registered REAL NOT NULL);
CREATE TABLE IF NOT EXISTS buy_quote_inputs(order_id TEXT PRIMARY KEY, quote_mint TEXT NOT NULL, amount TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS quote_sweeps(id TEXT PRIMARY KEY, wallet TEXT NOT NULL, mint TEXT NOT NULL,
 program TEXT NOT NULL, amount TEXT NOT NULL, min_slot INTEGER NOT NULL, recipe TEXT,
 state TEXT NOT NULL DEFAULT 'waiting', raw TEXT, signature TEXT, last_height INTEGER,
 min_out TEXT NOT NULL DEFAULT '0', updated REAL NOT NULL, reason TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS order_routes(order_id TEXT PRIMARY KEY, request TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS dev_exits(buy_id TEXT PRIMARY KEY, state TEXT NOT NULL,
 amount TEXT NOT NULL DEFAULT '0', raw TEXT, signature TEXT, last_height INTEGER,
 min_out TEXT NOT NULL DEFAULT '0', updated REAL NOT NULL, reason TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS token_dev_holdings(mint TEXT PRIMARY KEY, signature TEXT NOT NULL,
 wallet TEXT NOT NULL, slot INTEGER NOT NULL, observed REAL NOT NULL, state TEXT NOT NULL,
 detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS order_wallets(order_id TEXT NOT NULL, wallet TEXT NOT NULL,
 signature TEXT NOT NULL, slot INTEGER NOT NULL, PRIMARY KEY(order_id,wallet,signature));
CREATE INDEX IF NOT EXISTS order_wallets_wallet ON order_wallets(wallet,order_id);
CREATE TABLE IF NOT EXISTS token_entry_caps(mint TEXT PRIMARY KEY, signature TEXT NOT NULL,
 wallet TEXT NOT NULL, slot INTEGER NOT NULL, observed REAL NOT NULL, state TEXT NOT NULL,
 cap_usd_micros TEXT NOT NULL, threshold TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS order_sources(order_id TEXT, signature TEXT, slot INTEGER,
 PRIMARY KEY(order_id,signature));
CREATE TABLE IF NOT EXISTS events(event TEXT PRIMARY KEY, time INTEGER, signature TEXT);
CREATE INDEX IF NOT EXISTS events_time ON events(time);
CREATE TABLE IF NOT EXISTS votes(mint TEXT, wallet TEXT, time INTEGER, slot INTEGER,
 amount TEXT, pool TEXT, signature TEXT, PRIMARY KEY(mint,wallet));
CREATE INDEX IF NOT EXISTS votes_time ON votes(time);
CREATE TABLE IF NOT EXISTS signals(key TEXT PRIMARY KEY, order_id TEXT, state TEXT);
CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY, signal_key TEXT, mode TEXT,
 mint TEXT, pool TEXT, side TEXT, state TEXT, amount TEXT, min_out TEXT DEFAULT '0',
 signature TEXT UNIQUE, raw TEXT, last_height INTEGER, created REAL, updated REAL,
 reason TEXT DEFAULT '', rule_id TEXT DEFAULT '', quoted_out TEXT DEFAULT '0');
CREATE INDEX IF NOT EXISTS orders_state ON orders(state);
CREATE INDEX IF NOT EXISTS orders_signature ON orders(signature);
CREATE INDEX IF NOT EXISTS orders_created ON orders(created);
CREATE TABLE IF NOT EXISTS positions(mint TEXT, mode TEXT, pool TEXT, amount TEXT,
 entry_quote TEXT, entry_tokens TEXT, peak TEXT DEFAULT '0', rules TEXT DEFAULT '{}',
 updated REAL, PRIMARY KEY(mint,mode));
'''
AUDIT_SCHEMA = '''CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, time REAL,
 kind TEXT, detail TEXT); CREATE INDEX IF NOT EXISTS audit_time ON audit(time);'''


class Store:
    def __init__(self, directory, *, reuse_connections=False):
        self.directory = Path(directory)
        self.reuse_connections = reuse_connections
        self._connection_thread = threading.get_ident()
        self._idle_connections = {}
        # Live receipt evidence is deliberately not restored after a restart.
        self.stream_ready = asyncio.Event()
        self.live_stream_jobs = OrderedDict()
        self.live_receipts = OrderedDict()
        self.new_jobs = 0
        self.revisited_jobs = 0
        self.directory.mkdir(parents=True, exist_ok=True)
        for name, schema in [('funding', FUNDING_SCHEMA+LINEAGE_SCHEMA), ('trading', TRADING_SCHEMA), ('audit', AUDIT_SCHEMA+DECISION_SCHEMA)]:
            with self.db(name) as c:
                # Must be selected before first table creation; incremental
                # reclamation avoids a full-size VACUUM temporary copy.
                if c.execute('PRAGMA page_count').fetchone()[0] == 0:
                    c.execute('PRAGMA auto_vacuum=INCREMENTAL')
                c.execute('PRAGMA journal_mode=WAL')
                c.executescript(schema)

    @contextmanager
    def db(self, name):
        # A checked-out connection is never shared, including nested contexts.
        # Other threads use short-lived connections and SQLite's existing locks.
        pooled = self.reuse_connections and threading.get_ident() == self._connection_thread
        c = self._idle_connections.pop(name, None) if pooled else None
        if c is None:
            c = sqlite3.connect(self.directory/(name+'.sqlite3'), timeout=0.05, isolation_level=None)
            c.row_factory = sqlite3.Row
            c.execute('PRAGMA synchronous=NORMAL')
            c.execute('PRAGMA foreign_keys=ON')
        try:
            yield c
        finally:
            try:
                # Maintenance's deadline belongs to that operation, not the next
                # borrower. Clear it BEFORE rollback/reset SQL, which it can also
                # interrupt once the deadline has elapsed.
                c.set_progress_handler(None, 0)
                if c.in_transaction:
                    c.rollback()
                if pooled and self.reuse_connections and name not in self._idle_connections:
                    # Callers may tighten durability or set a short audit timeout.
                    # Reset only AFTER their commit/rollback, never before a send.
                    c.execute('PRAGMA synchronous=NORMAL')
                    c.execute('PRAGMA busy_timeout=50')
                    c.execute('PRAGMA query_only=OFF')
                    self._idle_connections[name] = c
                else:
                    c.close()
            except BaseException:
                c.close()
                raise

    def close(self):
        self.reuse_connections = False
        for c in self._idle_connections.values():
            c.close()
        self._idle_connections.clear()

    def rows(self, name, sql, params=()):
        with self.db(name) as c:
            return [dict(r) for r in c.execute(sql, params)]

    def audit(self, kind, detail):
        with self.db('audit') as c:
            c.execute('INSERT INTO audit(time,kind,detail) VALUES (?,?,?)',
                      (time.time(), kind, json.dumps(detail, separators=(',', ':'))[:4000]))

    def admit(self, item, ttl, now, *, lineage=None):
        if item.time+ttl <= now:
            return False
        with self.db('funding') as c:
            c.execute('BEGIN IMMEDIATE')
            if lineage is not None and lineage.config.lineage_enabled:
                if lineage_blocked(c, item.wallet):
                    c.commit()
                    return False
                if item.provider == 'cex-lineage':
                    parent = lineage.parent(c, item)
                    if not parent or c.execute('SELECT 1 FROM hotlist WHERE wallet=? AND expires>?',
                                               (item.wallet,now)).fetchone():
                        c.commit()
                        return False
                    c.execute('INSERT OR IGNORE INTO lineage_members VALUES (?,?,?,?)',
                              (item.wallet,parent['root'],parent['depth']+1,item.source))
                    # Existing membership cannot be reassigned to bypass a source claim.
                    saved = c.execute('SELECT root,parent FROM lineage_members WHERE wallet=?', (item.wallet,)).fetchone()
                    if saved['root'] != parent['root'] or saved['parent'] != item.source:
                        c.commit()
                        return False
                    c.execute('INSERT OR IGNORE INTO lineage_funding VALUES (?,?,?)',
                              (item.event,parent['event'],parent['root']))
                elif item.provider.startswith('cex:'):
                    c.execute('INSERT OR IGNORE INTO lineage_members VALUES (?,?,0,?)',
                              (item.wallet,item.wallet,''))
            cur = c.execute('INSERT OR IGNORE INTO funding VALUES (?,?,?,?,?,?,?,?,?)',
                (item.event, item.signature, item.wallet, item.source, item.provider,
                 str(item.amount), item.slot, item.time, item.time+ttl))
            if not cur.rowcount:
                c.commit()
                return False
            # A delayed/replayed deposit before a consumed buy cannot re-admit it.
            removed=c.execute('SELECT slot FROM hotlist_removals WHERE wallet=?',(item.wallet,)).fetchone()
            if removed and item.slot<=removed['slot']:
                c.execute('INSERT OR IGNORE INTO chain_checks VALUES (?,?,?)',(item.signature,item.slot,item.time))
                c.commit()
                return False
            # Revision is an append-only event rowid; hotlist is derived state.
            c.execute('INSERT INTO hotlist VALUES (?,?,?,?,?,?) ON CONFLICT(wallet) DO UPDATE SET '
                'event=excluded.event,slot=excluded.slot,time=excluded.time,expires=excluded.expires,revision=excluded.revision '
                'WHERE excluded.slot>hotlist.slot',
                (item.wallet, item.event, item.slot, item.time, item.time+ttl, cur.lastrowid))
            c.execute('INSERT OR IGNORE INTO chain_checks VALUES (?,?,?)', (item.signature, item.slot, item.time))
            c.commit()
        return True

    def hotlist(self, now):
        return {r['wallet']: r for r in self.rows('funding', 'SELECT * FROM hotlist WHERE expires>?', (now,))}

    def claim_create_alert(self, event):
        """Deduplicate dry create alerts across workers, commitments and restarts."""
        with self.db('funding') as c:
            return bool(c.execute('INSERT OR IGNORE INTO dry_create_alerts VALUES (?,?)',
                                  (event,time.time())).rowcount)

    def release_create_alert(self, event):
        """A full notification queue must not permanently silence this create."""
        with self.db('funding') as c:
            c.execute('DELETE FROM dry_create_alerts WHERE event=?',(event,))

    def record_creates(self, items):
        added=[]
        with self.db('funding') as c:
            c.execute('BEGIN IMMEDIATE')
            for item in items:
                cur=c.execute('INSERT OR IGNORE INTO launch_creates VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                    (item.event,item.signature,item.mint,item.creator,item.user,item.launchpad,item.quote_mint,
                     item.slot,item.time,'confirmed',json.dumps(item.dict(),ensure_ascii=False,separators=(',',':'))))
                upgraded=c.execute("UPDATE launch_creates SET status='confirmed',time=?,detail=? "
                    "WHERE event=? AND status='processed'",(item.time,json.dumps(item.dict(),ensure_ascii=False,
                    separators=(',',':')),item.event)).rowcount
                if cur.rowcount or upgraded:
                    added.append(item)
                    c.execute('INSERT OR IGNORE INTO chain_checks VALUES (?,?,?)',(item.signature,item.slot,item.time))
            c.commit()
        return added

    @staticmethod
    def _create_funding(c,item,now):
        if lineage_blocked(c, item.user):return None
        return c.execute('SELECT event,signature,provider,slot,time FROM funding WHERE wallet=? AND slot<? AND time<=? '
            'AND expires>? AND slot>COALESCE((SELECT slot FROM hotlist_removals WHERE wallet=?),-1) '
            'ORDER BY slot DESC,time DESC,rowid DESC LIMIT 1',
            (item.user,item.slot,item.time,now,item.user)).fetchone()

    @staticmethod
    def _funding_mature(funding,now,required):
        if required<=0:return True
        stamp=funding['time']
        return type(stamp)==int and stamp>0 and now-stamp>=required

    def create_alert_allowed(self,item,now,min_funding_age_seconds):
        """Apply the entry funding-age gate without consuming the dev's hotlist."""
        if min_funding_age_seconds<=0:return True
        with self.db('funding') as c:
            funded=self._create_funding(c,item,now)
        return funded is not None and self._funding_mature(funded,now,min_funding_age_seconds)

    def consume_dev_create(self,item,now,*,processed=False,min_funding_age_seconds=0,removal_reason='dev-create'):
        """Consume once and return the latest eligible funding for the age gate."""
        with self.db('funding') as c:
            c.execute('PRAGMA synchronous=FULL')
            c.execute('BEGIN IMMEDIATE')
            if lineage_blocked(c,item.user):
                c.commit()
                return False,'lineage-source-consumed',None
            funded=self._create_funding(c,item,now)
            if not funded:
                c.commit()
                return False,'dev-not-hotlisted-or-already-consumed',None
            if not consume_lineage(c,item.user,item.signature,item.slot):
                c.commit()
                return False,'lineage-source-consumed',dict(funded)
            prior=c.execute("SELECT 1 FROM launch_creates WHERE user=? AND slot<=? "
                "AND signature!=? AND status!='invalid' LIMIT 1",(item.user,item.slot,item.signature)).fetchone()
            c.execute('INSERT INTO hotlist_removals VALUES (?,?,?,?) ON CONFLICT(wallet) DO UPDATE SET '
                'slot=excluded.slot,signature=excluded.signature,reason=excluded.reason '
                'WHERE excluded.slot>hotlist_removals.slot',
                (item.user,item.slot,item.signature,removal_reason))
            c.execute('DELETE FROM hotlist WHERE wallet=? AND slot<=?',(item.user,item.slot))
            c.execute('DELETE FROM history_requests WHERE address=? AND NOT EXISTS '
                '(SELECT 1 FROM hotlist WHERE wallet=?)',(item.user,item.user))
            c.execute('INSERT OR IGNORE INTO launch_creates VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (item.event,item.signature,item.mint,item.creator,item.user,item.launchpad,item.quote_mint,
                 item.slot,item.time,'processed' if processed else 'confirmed',
                 json.dumps(item.dict(),ensure_ascii=False,separators=(',',':'))))
            c.commit()
        funding=dict(funded)
        if prior:return False,'previous-token-launch',funding
        # Mirror RH: too-young/unknown funding skips this launch after consuming
        # its hotlist. A job retry or later confirmation never buys it late.
        if not self._funding_mature(funding,now,min_funding_age_seconds):
            return False,'funding-age',funding
        return True,'hotlisted-dev-create',funding

    def finalize_creates(self, signature):
        with self.db('funding') as c:
            c.execute("UPDATE launch_creates SET status='finalized' WHERE signature=? AND status='confirmed'",(signature,))

    def eligible(self, wallet, slot, when, now):
        # Retain historical funding events across renewal. Same-slot ordering
        # is conservatively excluded instead of guessed from receive order.
        return bool(self.rows('funding', 'SELECT 1 FROM funding WHERE wallet=? AND slot<? AND time<=? '
                              'AND expires>? AND slot>COALESCE((SELECT slot FROM hotlist_removals WHERE wallet=?),-1) LIMIT 1',
                              (wallet, slot, when, now, wallet)))

    def remove_hotlist(self, trade, reason):
        """Persist consumption without deleting funding evidence or a newer deposit."""
        with self.db('funding') as c:
            c.execute('BEGIN IMMEDIATE')
            c.execute('INSERT INTO hotlist_removals VALUES (?,?,?,?) ON CONFLICT(wallet) DO UPDATE SET '
                      'slot=excluded.slot,signature=excluded.signature,reason=excluded.reason '
                      'WHERE excluded.slot>hotlist_removals.slot',
                      (trade.wallet,trade.slot,trade.signature,reason))
            c.execute('DELETE FROM hotlist WHERE wallet=? AND slot<=?',(trade.wallet,trade.slot))
            c.execute('DELETE FROM history_requests WHERE address=? AND NOT EXISTS '
                      '(SELECT 1 FROM hotlist WHERE wallet=?)',(trade.wallet,trade.wallet))
            c.commit()

    def mark_live(self, signature):
        now = time.monotonic()
        while self.live_receipts and next(iter(self.live_receipts.values())) < now-300:
            self.live_receipts.popitem(last=False)
        self.live_receipts.setdefault(signature, now)
        while len(self.live_receipts) > 10000:
            self.live_receipts.popitem(last=False)

    def is_live(self, signature, max_age):
        seen = self.live_receipts.get(signature)
        return seen is not None and 0 <= time.monotonic()-seen <= max_age

    def enqueue(self, signatures, now=None, *, live=False):
        signatures = list(dict.fromkeys(signatures))
        now = time.time() if now is None else now
        with self.db('funding') as c:
            c.execute('BEGIN IMMEDIATE')
            before = c.total_changes
            c.executemany("INSERT OR IGNORE INTO jobs(signature,state,first_seen,due) VALUES (?,'pending',?,?)",
                          [(s, now, now) for s in dict.fromkeys(signatures)])
            changed = c.total_changes-before
            c.commit()
        self.new_jobs += changed
        if live:
            for signature in signatures:
                self.mark_live(signature)
        return changed

    def prune_startup_jobs(self, now):
        """Remove stale admission work; order and confirmation evidence is separate."""
        with self.db('funding') as c:
            c.execute('BEGIN IMMEDIATE')
            deleted = c.execute("DELETE FROM jobs WHERE state='pending' AND first_seen<?",
                                (now-3600,)).rowcount
            # stream_payloads are removed by the jobs foreign-key cascade.
            c.commit()
        return deleted

    def due(self, limit, now, oldest=False, streamed=None, excluded=()):
        order = 'ASC' if oldest else 'DESC'
        lane = '' if streamed is None else (' AND '+('' if streamed else 'NOT ')+
            'EXISTS (SELECT 1 FROM stream_payloads p WHERE p.signature=jobs.signature)')
        excluded = tuple(excluded)
        if excluded:
            lane += ' AND signature NOT IN (' + ','.join('?' for _ in excluded) + ')'
        received_now = time.monotonic()

        def live_priority(signature):
            received = self.live_receipts.get(signature)
            return received if received is not None and 0 <= received_now-received <= 300 else -1

        with self.db('funding') as c:
            # Use process-local receipt evidence, never persisted stream flags.
            # Live work stays newest-first even on an oldest-history turn.
            c.create_function('live_priority', 1, live_priority)
            c.execute('BEGIN IMMEDIATE')
            rows = [dict(r) for r in c.execute('SELECT * FROM jobs WHERE state=\'pending\' AND due<=? '
                        f'{lane} ORDER BY live_priority(signature) DESC, first_seen {order} LIMIT ?', (now, *excluded, limit))]
            c.executemany('UPDATE jobs SET due=? WHERE signature=?', [(now+60, r['signature']) for r in rows])
            c.commit()
            c.create_function('live_priority', 1, None)
        return rows

    def wake_stream(self, signature):
        """Receipt hint only; workers recheck the committed job before claiming it."""
        if self.is_live(signature, 300):
            self.live_stream_jobs.setdefault(signature, None)
            while len(self.live_stream_jobs) > 4096:
                self.live_stream_jobs.popitem(last=False)
        self.stream_ready.set()

    def due_live_stream(self, now, excluded=()):
        # Avoid sorting the whole durable backlog for a freshly delivered create.
        # Evictions/retries remain in SQLite and use the ordinary recovery lane.
        for _ in range(min(64, len(self.live_stream_jobs))):
            signature = next(reversed(self.live_stream_jobs))
            if signature in excluded or not self.is_live(signature, 300):
                self.live_stream_jobs.pop(signature, None)
                continue
            with self.db('funding') as c:
                c.execute('BEGIN IMMEDIATE')
                row = c.execute("SELECT * FROM jobs WHERE signature=? AND state='pending' AND due<=? "
                    'AND EXISTS (SELECT 1 FROM stream_payloads WHERE signature=jobs.signature)',
                    (signature, now)).fetchone()
                if row:
                    c.execute('UPDATE jobs SET due=? WHERE signature=?', (now+60, signature))
                c.commit()
            self.live_stream_jobs.pop(signature, None)
            if row:
                return [dict(row)]
        return []

    def job_result(self, sig, state, reason='', slot=0):
        with self.db('funding') as c:
            c.execute('BEGIN IMMEDIATE')
            c.execute('UPDATE jobs SET state=?,reason=?,slot=? WHERE signature=?', (state, reason[:200], slot, sig))
            if state in ('done', 'expired'):
                c.execute('DELETE FROM stream_payloads WHERE signature=?', (sig,))
            c.commit()

    def finish_processed(self, signature, reason, slot):
        with self.db('funding') as c:
            c.execute('BEGIN IMMEDIATE')
            c.execute("UPDATE jobs SET state='done',reason=?,slot=? WHERE signature=? AND reason!='confirmed-follow-up'",
                      (reason,slot,signature))
            c.execute('DELETE FROM stream_payloads WHERE signature=?',(signature,))
            c.commit()

    def ignore_vote(self, trade):
        """Dedupe this ignored buy without revoking an earlier qualifying vote."""
        with self.db('trading') as c:
            c.execute('INSERT OR IGNORE INTO events VALUES (?,?,?)',(trade.event,trade.time,trade.signature))

    def reject_vote(self, trade):
        with self.db('trading') as c:
            c.execute('BEGIN IMMEDIATE')
            c.execute('INSERT OR IGNORE INTO events VALUES (?,?,?)',(trade.event,trade.time,trade.signature))
            c.execute('DELETE FROM votes WHERE mint=? AND wallet=? AND slot<=?',(trade.mint,trade.wallet,trade.slot))
            c.commit()

    def stream_state(self, name, default=None):
        rows = self.rows('funding', 'SELECT value FROM stream_state WHERE name=?', (name,))
        return json.loads(rows[0]['value']) if rows else default

    def set_stream_state(self, name, value):
        with self.db('funding') as c:
            c.execute('INSERT OR REPLACE INTO stream_state VALUES (?,?)', (name,json.dumps(value)))

    def stream_transaction(self, raw):
        """Commit the payload and job before acknowledging progress to the feed."""
        sig = raw['transaction']['signatures'][0]
        with self.db('funding') as c:
            c.execute('BEGIN IMMEDIATE')
            now = time.time()
            added = c.execute("INSERT OR IGNORE INTO jobs(signature,state,first_seen,due,slot) VALUES (?,'pending',?,?,?)",
                              (sig,now,now,raw['slot'])).rowcount
            keep_confirmed=False
            if raw.get('_stream',{}).get('commitment')=='processed':
                from features.funding.processed import Processed
                proof=Processed.record(c,raw,now)
                keep_confirmed=(proof['reason']=='create-backup-confirmed'
                                and proof['state'] in ('confirmed','finalized'))
            state = c.execute('SELECT state FROM jobs WHERE signature=?',(sig,)).fetchone()['state']
            # A late processed copy must never downgrade the verified backup
            # payload and cause Service to reject it as a non-pending proof.
            if state == 'pending' and not keep_confirmed:
                c.execute('INSERT OR REPLACE INTO stream_payloads VALUES (?,?)',(sig,json.dumps(raw)))
            c.commit()
        self.new_jobs += added
        if raw.get('_stream', {}).get('live'):
            self.mark_live(sig)
        # Same-loop producers wake the streamed worker only after durable commit.
        if state=='pending':self.wake_stream(sig)
        return added

    def stream_payload(self, signature):
        rows = self.rows('funding','SELECT raw FROM stream_payloads WHERE signature=?',(signature,))
        return json.loads(rows[0]['raw']) if rows else None

    def block_time(self, slot, value=None):
        with self.db('funding') as c:
            if value is not None:
                c.execute('INSERT OR REPLACE INTO block_times VALUES (?,?)',(slot,value))
                return value
            row = c.execute('SELECT time FROM block_times WHERE slot=?',(slot,)).fetchone()
            return row['time'] if row else None

    def request_history(self, address):
        self.request_histories([address])

    def request_histories(self, addresses):
        with self.db('funding') as c:
            c.execute('BEGIN IMMEDIATE')
            c.executemany('INSERT INTO history_requests(address,due) VALUES (?,?) ON CONFLICT(address) DO UPDATE SET '
                      'revision=revision+1,due=excluded.due', [(address,time.time()) for address in addresses])
            c.commit()

    def finish_history(self, row, *, retry=False, more=False):
        with self.db('funding') as c:
            if retry:
                c.execute('UPDATE history_requests SET due=?,attempts=attempts+1 WHERE address=? AND revision=?',
                          (time.time()+min(60,2**min(row['attempts'],6)),row['address'],row['revision']))
            elif more:
                # Successful continuation is work, not a failed attempt. Yield
                # to other addresses, preserving reconnect revisions via CAS.
                c.execute('UPDATE history_requests SET due=?,attempts=0 WHERE address=? AND revision=?',
                          (time.time()+1,row['address'],row['revision']))
            else:
                c.execute('DELETE FROM history_requests WHERE address=? AND revision=?',(row['address'],row['revision']))

    def retry(self, row, reason, now, max_age):
        expired = now-row['first_seen'] > max_age
        with self.db('funding') as c:
            c.execute('UPDATE jobs SET state=?,attempts=attempts+1,due=?,reason=? WHERE signature=?',
                ('expired' if expired else 'pending', now+min(60, 2**min(row['attempts'], 6)), reason[:200], row['signature']))
        return expired

    def cursor(self, address):
        rows = self.rows('funding', 'SELECT value FROM cursors WHERE address=?', (address,))
        return json.loads(rows[0]['value']) if rows else {}

    def save_cursor(self, address, value, signatures, revisit=False):
        with self.db('funding') as c:
            c.execute('BEGIN IMMEDIATE')
            now = time.time()
            before = c.total_changes
            c.executemany("INSERT OR IGNORE INTO jobs(signature,state,first_seen,due) VALUES (?,'pending',?,?)",
                          [(s, now, now) for s in signatures])
            inserted=c.total_changes-before
            before=c.total_changes
            if revisit:
                c.executemany("UPDATE jobs SET state='pending',due=? WHERE signature=? AND state='done'",
                              [(now,s) for s in signatures])
            revisited=c.total_changes-before
            c.execute('INSERT INTO cursors VALUES (?,?) ON CONFLICT(address) DO UPDATE SET value=excluded.value',
                      (address, json.dumps(value)))
            c.commit()
        self.new_jobs += inserted
        self.revisited_jobs += revisited

    def vote(self, trade):
        with self.db('trading') as c:
            c.execute('BEGIN IMMEDIATE')
            new = c.execute('INSERT OR IGNORE INTO events VALUES (?,?,?)',
                            (trade.event, trade.time, trade.signature)).rowcount
            if new:
                old = c.execute('SELECT * FROM votes WHERE mint=? AND wallet=?', (trade.mint, trade.wallet)).fetchone()
                if old and old['slot'] == trade.slot and old['signature'] != trade.signature:
                    # Ambiguous ordering within a slot: revoke; a later slot can restore.
                    c.execute("UPDATE votes SET amount='0' WHERE mint=? AND wallet=?", (trade.mint, trade.wallet))
                elif not old or trade.slot > old['slot']:
                    vote_time = trade.time if trade.side == 'buy' else (old['time'] if old else 0)
                    c.execute('INSERT OR REPLACE INTO votes VALUES (?,?,?,?,?,?,?)',
                        (trade.mint, trade.wallet, vote_time, trade.slot, str(trade.remaining), trade.pool, trade.signature))
            c.commit()
        return bool(new)

    def reserve(self, config, mint, pool, amount, side='buy', rule_id='', sources=(), *, check_market_cap=True,allow_pending_dev=True,reason=None,
                route_request=None, dev_watch=None):
        key = f'{config.strategy}:{config.mode}:{mint}'
        oid = uuid.uuid4().hex
        with self.db('trading') as c:
            if route_request is not None or dev_watch is not None:
                c.execute('PRAGMA synchronous=FULL')
            c.execute('BEGIN IMMEDIATE')
            if side == 'buy':
                dev=c.execute('SELECT * FROM token_dev_holdings WHERE mint=?',(mint,)).fetchone()
                if not dev_row_permitted(dev,config.max_dev_holding_tokens,allow_pending=allow_pending_dev):
                    c.commit()
                    return None
                cap=c.execute('SELECT state,cap_usd_micros FROM token_entry_caps WHERE mint=?',(mint,)).fetchone()
                limit=config.max_market_cap_usd_micros
                if check_market_cap and ((cap and (cap['state']!='allowed' or (limit and int(cap['cap_usd_micros'])>limit))) or (not cap and limit)):
                    c.commit()
                    return None
                if not c.execute("INSERT OR IGNORE INTO signals VALUES (?,?,'reserved')", (key, oid)).rowcount:
                    c.commit()
                    return None
            elif c.execute("SELECT 1 FROM orders WHERE mint=? AND mode=? AND side='sell' AND state IN "
                           "('reserved','signed','submitted','unknown','confirmed')", (mint, config.mode)).fetchone():
                c.commit()
                return None
            now = time.time()
            c.execute('INSERT INTO orders(id,signal_key,mode,mint,pool,side,state,amount,created,updated,rule_id,reason) '
                      "VALUES (?,?,?,?,?,?,'reserved',?,?,?,?,?)",
                      (oid, key, config.mode, mint, pool, side, str(amount), now, now, rule_id, reason))
            c.executemany('INSERT OR IGNORE INTO order_wallets VALUES (?,?,?,?)',
                          [(oid,r['wallet'],r['signature'],r['slot']) for r in sources])
            c.executemany('INSERT OR IGNORE INTO order_sources VALUES (?,?,?)',
                          [(oid,r['signature'],r['slot']) for r in sources])
            if route_request is not None:
                c.execute('INSERT INTO order_routes VALUES (?,?)',(oid,json.dumps(route_request)))
            if dev_watch is not None:
                c.execute('INSERT INTO dev_sell_watches VALUES (?,?,?)',(oid,*dev_watch))
            c.commit()
        return oid

    def order(self, oid):
        return self.rows('trading', 'SELECT * FROM orders WHERE id=?', (oid,))[0]

    def update_order(self, oid, **fields):
        allowed = {'state','signature','raw','last_height','reason','min_out','quoted_out'}
        if not fields or set(fields)-allowed:
            raise ValueError('invalid-order-update')
        with self.db('trading') as c:
            c.execute('UPDATE orders SET '+','.join(k+'=?' for k in fields)+',updated=? WHERE id=?',
                      (*fields.values(), time.time(), oid))

    def fail_order(self, oid, reason, state='failed'):
        with self.db('trading') as c:
            c.execute('BEGIN IMMEDIATE')
            c.execute('UPDATE orders SET state=?,reason=?,updated=? WHERE id=?', (state, reason, time.time(), oid))
            c.execute('DELETE FROM signals WHERE order_id=?', (oid,))
            if state=='failed':self._clear_failed_dev_watch(c,oid)
            c.commit()

    @staticmethod
    def _clear_failed_dev_watch(c,oid):
        # Preserve sale evidence and any already signed exit for reconciliation.
        c.execute('DELETE FROM dev_sell_watches WHERE buy_id=?',(oid,))
        c.execute("UPDATE dev_sell_events SET state='ignored',reason='buy-failed' WHERE buy_id=? AND state='pending'",(oid,))
        c.execute("UPDATE dev_exits SET state='cancelled',reason='buy-failed',updated=? "
                  "WHERE buy_id=? AND signature IS NULL AND state='waiting'",(time.time(),oid))

    def retire_failed_dev_watches(self,oid=None):
        with self.db('trading') as c:
            c.execute('BEGIN IMMEDIATE')
            query="SELECT id FROM orders WHERE side='buy' AND state='failed'"
            if oid is None:
                query+=" AND (id IN (SELECT buy_id FROM dev_sell_watches) OR id IN (SELECT buy_id FROM dev_sell_events WHERE state='pending') OR id IN (SELECT buy_id FROM dev_exits WHERE state='waiting' AND signature IS NULL))"
            else:query+=' AND id=?'
            for row in c.execute(query,() if oid is None else (oid,)).fetchall():
                self._clear_failed_dev_watch(c,row['id'])
            c.commit()

    def fill(self, oid, tokens, quote, now=None):
        if tokens <= 0 or quote <= 0:
            raise ValueError('nonpositive-fill')
        with self.db('trading') as c:
            c.execute('BEGIN IMMEDIATE')
            row = dict(c.execute('SELECT * FROM orders WHERE id=?', (oid,)).fetchone())
            if row['state'] in ('finalized', 'dry-filled'):
                c.commit()
                return False
            now = time.time() if now is None else now
            if row['side'] == 'buy':
                if c.execute('SELECT 1 FROM positions WHERE mint=? AND mode=? AND amount!=\'0\'', (row['mint'],row['mode'])).fetchone():
                    raise ValueError('position-already-exists')
                from features.strategy.market_index import register_fill
                register_fill(c,row,tokens,quote,now)
                exited=c.execute("SELECT amount FROM dev_exits WHERE buy_id=? AND state='finalized'",(oid,)).fetchone()
                remaining=max(0,tokens-int(exited['amount'])) if exited else tokens
                c.execute('INSERT OR REPLACE INTO positions VALUES (?,?,?,?,?,?,?,?,?)',
                    (row['mint'], row['mode'], row['pool'], str(remaining), str(quote), str(tokens), '0', '{}', now))
            else:
                p = dict(c.execute('SELECT * FROM positions WHERE mint=? AND mode=?', (row['mint'],row['mode'])).fetchone())
                if tokens > int(p['amount']):
                    raise ValueError('sale-exceeds-recorded-position')
                rules = json.loads(p['rules'])
                if row['rule_id']:
                    rules[row['rule_id']] = 'done'
                c.execute('UPDATE positions SET amount=?,rules=?,updated=? WHERE mint=? AND mode=?',
                    (str(int(p['amount'])-tokens), json.dumps(rules), now, row['mint'],row['mode']))
            state = 'dry-filled' if row['mode'] == 'dry' else 'finalized'
            c.execute('UPDATE orders SET state=?,updated=? WHERE id=?', (state,now,oid))
            c.execute('UPDATE signals SET state=? WHERE order_id=?', (state,oid))
            c.commit()
        return True

    def invalidate(self, signature):
        # Only a finalized error proves rollback. Missing RPC history does not.
        with self.db('funding') as c:
            c.execute('BEGIN IMMEDIATE')
            affected = invalidate_lineage(c, signature)
            c.execute('DELETE FROM funding WHERE signature=?', (signature,))
            c.execute("UPDATE launch_creates SET status='invalid' WHERE signature=?",(signature,))
            for wallet in affected:
                c.execute('DELETE FROM hotlist WHERE wallet=?', (wallet,))
                if lineage_blocked(c,wallet):continue
                latest = c.execute('SELECT rowid,* FROM funding WHERE wallet=? AND slot>COALESCE('
                                   '(SELECT slot FROM hotlist_removals WHERE wallet=?),-1) ORDER BY slot DESC LIMIT 1', (wallet,wallet)).fetchone()
                if latest:
                    c.execute('INSERT INTO hotlist VALUES (?,?,?,?,?,?)', (wallet, latest['event'],latest['slot'],latest['time'],latest['expires'],latest['rowid']))
            # Restore only a proven invalid create's own consumption. A later
            # launch/buy tombstone or newer funding must never be overwritten.
            consumed=[r['wallet'] for r in c.execute("SELECT wallet FROM hotlist_removals "
                "WHERE signature=? AND reason IN ('dev-create','dev-create-disabled')",(signature,))]
            c.execute("DELETE FROM hotlist_removals WHERE signature=? AND reason IN ('dev-create','dev-create-disabled')",(signature,))
            for wallet in consumed:
                if lineage_blocked(c,wallet):continue
                latest=c.execute('SELECT rowid,* FROM funding WHERE wallet=? AND expires>? '
                    'ORDER BY slot DESC,rowid DESC LIMIT 1',(wallet,time.time())).fetchone()
                if latest:
                    c.execute('INSERT INTO hotlist VALUES (?,?,?,?,?,?) ON CONFLICT(wallet) DO UPDATE SET '
                        'event=excluded.event,slot=excluded.slot,time=excluded.time,expires=excluded.expires,revision=excluded.revision '
                        'WHERE excluded.slot>hotlist.slot',(wallet,latest['event'],latest['slot'],latest['time'],
                        latest['expires'],latest['rowid']))
            c.execute('DELETE FROM chain_checks WHERE signature=?', (signature,))
            c.commit()
        with self.db('trading') as c:
            c.execute('DELETE FROM votes WHERE signature=?', (signature,))

