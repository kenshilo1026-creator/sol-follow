"""Non-blocking, bounded notification/audit sink with fault deduplication."""
import asyncio
from contextlib import asynccontextmanager, suppress
from chain_common.public_rpc import rpc_notices
from chain_common.simulation_diagnostics import pump_curve_complete
from chain_common.rpc_diagnostics import REASONS as RPC_REASONS, rpc_details
import logging
import html
import re
import time
import aiohttp

log = logging.getLogger('sol-follow')


def health_log(detail):
    """Compact journal output; the audit queue retains the full diagnostics."""
    result = {key: detail[key] for key in ('pending', 'oldest_s', 'completed', 'expired') if key in detail}
    result['funding_ws'] = detail.get('ws_connected', False)
    stream = detail.get('hotlist_stream')
    if stream is not None:
        result.update(hotlist=stream.get('addresses', 0), stream=stream.get('connected', False))
    backup = detail.get('create_backup')
    if backup is not None:
        result['backup'] = backup.get('connected', False)
    result['rpc_429'] = {
        'background': detail.get('background_public_rpc', {}).get('rate_limited', 0),
        'execution': detail.get('execution_rpc', {}).get('rate_limited', detail.get('rpc_429', 0)),
        'reads': detail.get('execution_reads', {}).get('rate_limited', 0),
    }
    result['get_transaction'] = {
        lane: detail.get(lane, {}).get('methods', {}).get('getTransaction', 0)
        for lane in ('background_public_rpc', 'funding_history_rpc')
    }
    for lane in ('execution_rpc', 'execution_reads', 'create_backup_rpc'):
        result['get_transaction'][lane] = [
            {'source': row['source'], 'calls': row.get('methods', {}).get('getTransaction', 0)}
            for row in detail.get(lane, {}).get('method_counts', [])
        ]
    result['funding_receipt_reuse'] = detail.get('funding_receipt_reuse', {})
    result['funding_read_reuse'] = {lane:detail[lane]['read_reuse']
        for lane in ('funding_check_rpc','source_history_rpc')
        if isinstance(detail.get(lane,{}).get('read_reuse'),dict)}
    result['send_health'] = detail.get('execution_rpc', {}).get('send_health', {})
    reads=detail.get('quote_cache',{}).get('accountReads')
    if isinstance(reads,dict) and reads:result['cache_reads']=reads
    blockhash=detail.get('quote_cache',{}).get('blockhashRefresh')
    if isinstance(blockhash,dict):result['blockhash_refresh']=blockhash
    recovery=detail.get('quote_cache',{}).get('recovery')
    if isinstance(recovery,dict) and recovery.get('failures'):result['cache_recovery']=recovery
    market = detail.get('market_feed', {})
    if market.get('watched') or market.get('uncovered'):
        result['sell_uncovered'] = market.get('uncovered', 0)
    return result


BUY_TITLES = {
    'holder exit submitted':'人氣不足：全倉賣單已送出',
    'holder exit finalized':'人氣不足：全倉賣出成交',
    'holder exit deferred':'人氣不足：賣出失敗，稍後重試',
    'holder exit unknown':'人氣不足：賣單結果未知，核對原交易',
    'holder exit retry':'人氣不足：鏈上賣出失敗，準備重試',
    'holder exit dry run':'人氣不足：dry 模式，沒有實際賣出',
    'take profit submitted':'止盈／止損：賣單已送出',
    'take profit finalized':'止盈／止損：賣出已完成',
    'take profit deferred':'止盈／止損：暫緩，稍後重試',
    'take profit unknown':'止盈／止損：結果未知，核對原交易',
    'quote sweep submitted':'報價幣換 SOL：已送出', 'quote sweep finalized':'報價幣換 SOL：已完成',
    'quote sweep deferred':'報價幣換 SOL：暫緩，保留餘額稍後重試',
    'quote sweep unknown':'報價幣換 SOL：結果未知，保留原交易核對',
    'dev sell catch-up incomplete':'dev 賣出歷史補查未完成，部分斷線事件可能遺漏',
    'dev sell detected':'dev 已賣出：觸發剩餘持倉 100% 跟賣',
    'dev sell check stopped':'dev 賣出核對超過 10 分鐘仍失敗，停止核對',
    'dev exit submitted':'dev 保護：賣單已送出', 'dev exit finalized':'FOLLOW DEV SELL 成交',
    'dev exit deferred':'dev 保護：賣出失敗，稍後重試', 'dev exit unknown':'dev 保護：賣單結果未知，保留原交易核對',
    'dev exit retry':'dev 保護：鏈上賣出失敗，準備重試', 'dev exit dry run':'dev 保護：dry 模式，沒有實際賣出',
    'target buy skipped':'跟買已跳過', 'non-SOL buy skipped':'非 SOL 跟買已跳過',
    'buy rejected':'跟買失敗（未送出）', 'buy deferred':'跟買送單結果未知',
    'buy failed on chain':'跟買鏈上失敗', 'buy fill requires review':'跟買實收異常',
    'buy status unknown after expiry; reservation retained':'跟買狀態未知（保留訂單）',
}


def message(kind, detail):
    if kind in ('cache recovery failed','cache recovery paused','cache recovery restored'):
        if kind=='cache recovery restored':return '✅ [SOL] 帳戶快取連續健康 60 秒，失敗計數已清零。'
        reason={'websocket-close':'帳戶 WebSocket 斷線','websocket-error':'帳戶 WebSocket 錯誤',
                'subscription-failed':'帳戶訂閱失敗','repair-failed':'帳戶快取補讀失敗',
                'warm-failed':'快取預熱失敗','blockhash-failed':'Blockhash 更新失敗'}.get(detail.get('reason'),'快取更新失敗')
        paused=kind=='cache recovery paused'
        return ('⛔ [SOL] 快取失敗達上限，已暫停' if paused else '⚠️ [SOL] 快取更新失敗')+(
            f"\n原因: {reason}\n失敗次數: {detail.get('failures')}/{detail.get('limit')}\n"+(
            '已停止帳戶快取訂閱、背景預熱／補讀及 blockhash 定時更新；新買入會跳過。\n'
            '現有持倉賣出及其他服務仍運行，所需 RPC 仍會計費。\n'
            '修正端點後，手動重啟 sol-follow 才恢復快取。' if paused else
            '背景會限次重試；連續健康 60 秒才清零，達上限後需手動重啟。'))
    if kind=='buy failed on chain':
        from features.notifications.chain_failures import buy_slippage
        if buy_slippage(detail.get('chain_details')):
            return ('[SOL] 超過滑點，買入失敗'
                    f"\n模式: {detail.get('mode','未知')}\n代幣: {detail['mint']}"
                    '\n原因: 可買入數量低於設定的最低實收數量'
                    '\n錯誤碼: Pump 6042 / BuySlippageBelowMinTokensOut'
                    '\n結果: 鏈上交易失敗，未買入；仍有網路交易費'
                    f"\n交易簽名: {detail['signature']}\n訂單: {detail['order']}")
    if kind=='holder check unavailable':
        from features.strategy.holder_diagnostics import lines as holder_failure_lines
        failures=holder_failure_lines(detail)
        cause='\n'.join(failures) if failures else '原因: 未取得可驗證的持有人數（無詳細原因紀錄）'
        return (f"⚠️ [SOL] 人氣檢查未完成\n代幣: {detail['mint']}"
                f"\n持有人門檻: {detail['minimum']}\n{cause}"
                '\n本次檢查已結束，未因未知人數賣出；原有持倉監控繼續。')

    if (kind=='buy rejected' and detail.get('outcome')=='not-submitted'
            and detail.get('signed') is False and pump_curve_complete(detail.get('simulation_details'))):
        lines=['⏭️ [SOL] 曲線已完成，跳過買入',f"模式: {detail.get('mode','未知')}",
               f"代幣: {detail['mint']}",
               '原因: 模擬時 Pump bonding curve 已完成（6005 / BondingCurveComplete）',
               '結果: 未簽署、未送出，沒有本次買單的鏈上交易費']
        if detail.get('simulation_details',{}).get('slot') is not None:
            lines.append(f"模擬 slot: {detail['simulation_details']['slot']}")
        for key,label in [('source_wallet','目標錢包'),('source_signature','目標交易'),('order','訂單')]:
            if detail.get(key):lines.append(f"{label}: {detail[key]}")
        return '\n'.join(lines)[:3900]

    if kind=='hotlist stream stale; reconnecting':
        lines=['⚠️ [SOL] Hotlist 串流區塊時間落後，正在重連',
               f"Slot: {detail['slot']}",
               f"本機與區塊時間差: {detail['lag_seconds']} 秒（門檻 {detail['maximum_seconds']} 秒）",
               f"持續超標: {detail['stale_for_seconds']} 秒"]
        if 'source_age_s' in detail:
            lines.extend([f"本機與上游訊息時間差: {detail['source_age_s']} 秒",
                          f"上游訊息與區塊時間差: {detail['source_block_lag_s']} 秒"])
        else:lines.append('上游訊息時間: 未提供，暫無法區分傳輸延遲與區塊時間落後')
        for kind,label in [('block_meta','區塊'),('transaction','交易')]:
            value=detail.get(kind+'_accept_p95_ms')
            if value is not None:lines.append(f'本地{label}處理 P95: {value} ms')
        if 'ipc_queue_ms' in detail:
            lines.append(f"接收 process → 主服務等待: {detail['ipc_queue_ms']} ms")
        if 'read_ready_wait_ms' in detail:
            lines.append(f"讀取完成後等待處理: {detail['read_ready_wait_ms']} ms")
        if 'event_loop_lag_max_ms' in detail:
            lines.append(f"近 60 秒事件迴圈最大延遲: {detail['event_loop_lag_max_ms']} ms")
        lines.append('時間差可能受時鐘偏差影響；超時買入訊號仍會跳過。')
        return '\n'.join(lines)
    if kind=='positions retained for exit management':
        mints='、'.join(detail.get('position_mints',[])) or '無'
        return (f"[SOL] 啟動後保留持倉管理\n本地持倉紀錄: {mints}"
                f"\n另需保留的舊訂單: {len(detail.get('orders',[]))} 筆"
                "\n保留原有紀錄供賣出與交易核對使用；不是新增買單。")
    if kind=='funding queue unavailable':
        code=detail.get('sqlite_name') or detail.get('type','未知')
        return (f"⚠️ [SOL] 資格工作佇列暫時無法處理\n原因: {detail.get('reason','需查看服務日誌定位')}"
                f"\n錯誤: {code}\n位置: {detail.get('location','未知')}"
                "\n本輪工作未能正常處理，稍後重試；持續失敗會延誤入金資格及跟買訊號處理。")
    if kind=='buy rejected' and detail.get('reason')=='buy-cache-miss' and detail.get('outcome')=='not-submitted':
        lines=['⚠️ [SOL] 沒有快取，跳過買入',f"模式: {detail.get('mode','未知')}",f"代幣: {detail['mint']}",
               '原因: 組單所需快取缺失或失效，未等待即時補讀', '結果: 未簽署、未送出']
        for key,label in [('source_wallet','目標錢包'),('source_signature','目標交易'),('order','訂單')]:
            if detail.get(key):lines.append(f"{label}: {detail[key]}")
        return '\n'.join(lines)[:3900]
    if kind=='buy finalized':
        lines=['✅ [SOL][LIVE] 買入成交',f"代幣: {detail['mint']}"]
        if detail.get('buy_cache_only') is True:lines.append('使用已有快取快速買入')
        name=detail.get('name');symbol=detail.get('symbol')
        if name or symbol:lines.append('名稱: '+(name or '')+(f' ({symbol})' if symbol else ''))
        if detail.get('launchpad'):lines.append(f"平台: {detail['launchpad']}")
        lines.append(f"買入預算: {detail['buy_sol']} SOL")
        if 'token_amount' in detail:lines.append(f"實收: {detail['token_amount']} {symbol or 'tokens'}")
        else:lines.append(f"實收（最小單位）: {detail['tokens']}")
        lines.append(f"錢包: {detail['wallet']}")
        if detail.get('dev'):lines.append(f"Dev: {detail['dev']}")
        if 'network_fee_sol' in detail:lines.append(f"網路費: {detail['network_fee_sol']} SOL")
        slot=f"成交 slot: {detail['slot']}"
        if 'slot_delta' in detail:
            slot+=('（與來源交易同 slot）' if detail['slot_delta']==0
                   else f"（較來源交易 {detail['slot_delta']:+d} slots）")
        lines.extend([slot,'交易: '+detail['transaction_url']])
        return '\n'.join(lines)[:3900]
    if kind=='service started':
        mode='Dry run' if detail['mode']=='dry' else 'live'
        return f'sol-follow 開始 ({mode})'
    if kind=='dry create detected':
        commitment='processed（尚未確認）' if detail['commitment']=='processed' else 'confirmed'
        return (f"🔎 [SOL] Dry run 偵測到 create\nLaunchpad: {detail['launchpad']}"
                f"\n代幣: {detail['mint']}\ndev（發幣錢包）: {detail['user']}"
                f"\n交易: {detail['signature']}\nSlot: {detail['slot']}"
                f"\n指令: {detail['instruction_path']}\n確認狀態: {commitment}"
                f"\n名稱: {detail['name']}\nSymbol: {detail['symbol']}"
                "\nDry run：沒有實際下單。")[:3900]
    if kind=='dev holding entry check':
        state='dev 持倉超標，代幣已排除' if detail['state']=='blocked' else 'dev 持倉無法判定，代幣已排除'
        return (f"⚠️ [SOL] {state}\n代幣: {detail['mint']}\ndev: {detail.get('creator','未知')}"
                f"\n持倉（token）: {detail.get('holding_tokens','未知')}\n上限（token）: {detail['limit_tokens']}"
                f"\n原因: {detail['reason']}\n排除紀錄跨重啟保留，不再重查。"
                + ('\n已成交跟買將觸發全數賣回報價幣。' if detail['state']=='blocked'
                   else '\n未能證實超標：停止新增跟買，已有持倉不因此自動賣出。'))
    if kind=='market cap entry check':
        state='超過市值上限，已持續排除' if detail['state']=='blocked' else '首次市值未能判定，暫不放行'
        return (f"⚠️ [SOL] {state}\n代幣: {detail['mint']}"
                f"\n首次市值（USD）: {detail.get('market_cap_usd') or '未知'}"
                f"\n上限（USD）: {detail['limit_usd']}\n原因: {detail.get('reason',detail['state'])}"
                "\n紀錄跨重啟保留；手動 reset 後才重新檢查。")
    if kind=='qualification backlog':
        reason='隊列連續 3 分鐘增加，處理速度追不上新增速度' if detail['reason']=='growing' else '最舊工作等待超過 5 分鐘'
        return (f"⚠️ [SOL] 入場／交易資格處理隊列積壓\n{reason}"
                f"\n待處理: {detail['pending']} 筆（包括尚未解碼的工作）"
                f"\n本分鐘淨增加: {detail['pending_delta']} 筆\n最舊等待: {detail['oldest_s']} 秒"
                "\n本輪積壓只通知一次，恢復後再次積壓才重新通知。")
    if kind=='funding RPC unavailable':
        return (f"⚠️ [SOL] 入金 RPC 查詢失敗\n方法: {detail['method']}"
                "\n公共 RPC 與 Alchemy 均未能取得有效結果，稍後重試。")
    if kind=='confirmation RPC unavailable':
        return (f"⚠️ [SOL] 交易確認查詢失敗\n方法: {detail['method']}"
                "\n公共 RPC 與 Alchemy 均未能取得有效結果，保留待確認紀錄，稍後重試。")
    if kind=='trading RPC unavailable':
        return (f"⚠️ [SOL] 交易 RPC 持續失敗超過 1 分鐘\n通道: {detail['lane']}"
                f"\n方法: {detail['method']}\n主、後備均未取得有效結果；已簽名交易保留待確認。")
    if kind=='market feed unavailable':
        return ("⚠️ [SOL] 賣出監聽覆蓋不足超過 1 分鐘"
                f"\n未覆蓋地址: {detail['uncovered']}\n持續重連及補查，賣出偵測可能延遲。")
    if kind=='market feed recovered':
        return '[SOL] 賣出監聽已恢復'
    if kind in ('public RPC 429','Alchemy RPC 429'):
        provider='Alchemy' if kind=='Alchemy RPC 429' else '公共'
        return (f"⚠️ [SOL] {provider} RPC 429 限流\n來源: {detail['source']}"
                f"\n方法: {detail['method']}\n通道: {detail['transport']}")
    if kind not in BUY_TITLES:
        return f'[SOL] {kind}\n{detail}'[:3900]
    lines=[f"[SOL] {BUY_TITLES[kind]}"]
    fields=[('holders','持有人數'),('minimum','最低持有人數'),('mode','模式'),('mint','代幣'),('quote_mint','報價幣'),('stage','階段'),
            ('rule_type','規則類型'),('thresholds','規則門檻'),('gain_percent','Spot index 盈虧（%）'),
            ('received','實收報價幣（最小單位）'),('reason','原因'),
            ('fee_actual_percent','檢查費率'),('fee_limit_percent','設定上限'),('fee_parameter','對應設定'),
            ('outcome','結果'),('route','路徑'),('amount','數量（最小單位）'),('source_wallet','目標錢包'),
            ('wallet','目標錢包'),('source_signature','目標交易'),('signature','交易簽名'),('order','訂單'),
            ('sol_lamports','換回 SOL（lamports，未扣網路費／租金）')]
    for field,label in fields:
        if field=='wallet' and detail.get('source_wallet'):
            continue
        if field=='signature' and detail.get('signature')==detail.get('source_signature'):
            continue
        value=detail.get(field)
        if field=='reason' and value in ('execution-rpc-unavailable','execution-context-behind'):
            value=f'{RPC_REASONS[value]}（{value}）'
        if field=='reason' and value in ('pool-fee-limit','total-fee-limit','token-tax-limit','quote-token-tax-limit'):
            translated={'pool-fee-limit':'單一交易池費率超過上限（含協議及適用的 creator 費）',
                        'total-fee-limit':'交易路徑合計費率超過上限',
                        'token-tax-limit':'目標代幣轉帳稅率超過上限（含已排程的新稅率）',
                        'quote-token-tax-limit':'報價幣轉帳稅率超過上限（含已排程的新稅率）'}
            value=f'{translated[value]}（{value}）'
        if value is not None:
            lines.append(f'{label}: {value}')
    if kind == 'buy rejected':
        from features.notifications.buy_failures import build_timeout_lines
        lines.extend(build_timeout_lines(detail))
    from chain_common.build_diagnostics import exception_details
    exception=exception_details(detail.get('sdk_exception'))
    if exception:
        lines.append('組單例外: '+' / '.join(exception[k] for k in ('category','code','phase') if k in exception))
    diagnostic=rpc_details(detail.get('rpc_details'))
    if diagnostic:
        lines.append(f"RPC 方法: {diagnostic['method']}")
        latest={row.get('provider','unknown'):row for row in diagnostic['failures']}
        for provider,row in latest.items():
            label={'primary':'主 RPC','fallback':'備援 RPC'}.get(provider,'RPC')
            if row.get('source')=='alchemy':label+='（Alchemy）'
            cause=RPC_REASONS[row['reason']]
            if 'attempt' in row:cause+=f"，嘗試 {row['attempt']} 次"
            if 'http_status' in row:cause+=f"，HTTP {row['http_status']}"
            if 'rpc_code' in row:cause+=f"，RPC code {row['rpc_code']}"
            if 'required_slot' in row and row['reason']=='execution-context-behind':
                cause+=f"，所需 slot {row['required_slot']}"
                if 'context_slot' in row:cause+=f"，回報 slot {row['context_slot']}"
            lines.append(f'{label}: {cause}')
    return '\n'.join(lines)[:3900]


def telegram_message(kind, detail):
    """RH-style copyable token addresses; other text remains literal HTML-safe text."""
    text=html.escape(message(kind,detail),quote=False)
    alphabet='1-9A-HJ-NP-Za-km-z'
    tokens={value for key in ('mint','quote_mint','base_mint','token_address','token')
            if isinstance(value:=detail.get(key),str)
            and re.fullmatch('['+alphabet+']{32,44}',value)}
    if not tokens:return text
    pattern=r'(?<!['+alphabet+'])('+'|'.join(re.escape(v) for v in sorted(tokens))+r')(?!['+alphabet+'])'
    # Format only after the existing plain-text truncation, so tags stay closed.
    return re.sub(pattern,lambda match:'<code>'+match.group(0)+'</code>',text)


class Notices:
    def __init__(self, config, store):
        self.config, self.store = config, store
        self.queue = asyncio.Queue(maxsize=1000)
        self.last = {}
        self.dropped = 0

    def emit(self, kind, detail, *, alert=False, key=None, interval=300):
        now = time.monotonic()
        if key and now-self.last.get(key, -1e12) < interval:
            return
        if key:
            self.last[key] = now
        log_detail = detail
        if kind == 'hotlist-add':
            log_detail = {'wallet': detail.get('wallet'), 'tx': detail.get('signature'),
                          'source': detail.get('provider') or detail.get('source')}
        elif kind == 'health':
            log_detail = health_log(detail)
        log.log(logging.WARNING if alert else logging.INFO, '[SOL] %s %s', kind, log_detail)
        try:
            self.queue.put_nowait((kind, detail, alert))
            return True
        except asyncio.QueueFull:
            self.dropped += 1
            log.error('[SOL] audit/notification queue full dropped=%s', self.dropped)
            return False

    @asynccontextmanager
    async def running(self):
        # Start before startup RPCs; allow queued alerts to drain on failure.
        with rpc_notices(self):
            task=asyncio.create_task(self.run())
            try:
                yield
            finally:
                try:
                    await asyncio.wait_for(self.queue.join(),timeout=10)
                except asyncio.TimeoutError:
                    log.error('[SOL] notification drain timed out pending=%s',self.queue.qsize())
                finally:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task

    async def run(self):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
            while True:
                kind, detail, alert = await self.queue.get()
                try:
                    if self.store is not None:
                        self.store.audit(kind, detail)
                except Exception as exc:
                    log.error('[SOL] audit unavailable type=%s; runtime evidence is separate', type(exc).__name__)
                if alert and self.config.telegram_token and self.config.telegram_chat:
                    try:
                        async with session.post('https://api.telegram.org/bot'+self.config.telegram_token+'/sendMessage',
                            json={'chat_id':self.config.telegram_chat,'text':telegram_message(kind,detail),
                                  'parse_mode':'HTML'}) as response:
                            if response.status != 200:
                                log.error('[SOL] Telegram failed HTTP=%s', response.status)
                    except Exception as exc:
                        log.error('[SOL] Telegram unavailable type=%s', type(exc).__name__)
                self.queue.task_done()
