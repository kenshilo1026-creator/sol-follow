# 送單診斷與延遲比較

## 每筆送單

`dev_audit` 的 `detail.send_diagnostics` 保留 primary／fallback 的開始、完成時間、結果及先取得有效 ACK 的 `winner`。兩個 task 同時完成時，以實際完成順序選擇 winner，不再偏向 primary。較慢請求可能在第一個有效 ACK 後取消；cancelled 不能當作拒絕或未廣播。

失敗只保留 allowlist 欄位：`reason`、`http_status`、`rpc_code`、`context_slot`、`required_slot`、`cooldown_remaining_ms`、`cooldown_scope`。不保存端點 URL、key、原始錯誤訊息或交易位元組。scope 分為共享端點、client、router。`health.send_health` 保留每條通道最近已完成的送單結果與時間；不是即時可用性保證。

429 的端點冷卻仍由所有 lane 共用，到期後後續送單會重新嘗試。不可清除有效冷卻或換個 client 繞過限流。wrong-chain 不會收到已簽名交易。若持續 403／429 或端點不支援送單，需修正提供商設定或設定可用的 `SOL_EXECUTION_RPC_FALLBACK_HTTP_URL`；讀取成功不等於可以送單。

VPS journal 顯示 09:43:23.385 UTC 的 background getTransaction 收到 HTTP 429，09:43:24.710 才開始這筆送單；前面數分鐘也重複 429 和 endpoint-cooling。這支持共享冷卻阻擋 fallback 的判斷，但舊送單 audit 未保留當次 Retry-After，不能聲稱完全還原那次例外。

當公開端點同時是兩條送單通道之一，且已有不同的 Alchemy 收據來源時，funding、source-history、create-backup 的 `getTransaction` 改由 Alchemy 處理；Alchemy 暫時不可用會交回既有待重試流程，不再向公開送單端點大量補讀。其他讀取方法維持原有分流。只有公開 RPC 的安裝不會因此失去收據讀取。啟動紀錄 `public_send_reserved_from_receipts`、funding snapshot 的 `public_receipts=false` 可核對政策。

這會把原本成功於公開端點的這部分收據用量移到 Alchemy，須觀察其 CU；已由串流／本地快取取得的收據仍沿用原有重用流程。政策降低背景收據觸發公開端點限流的機會，不保證公開端點從不限流。部署後仍需真實訂單的兩端 send diagnostics 才能確認恢復；不得以本地測試宣稱已恢復 VPS 雙通道。

## 唯讀工具

更新程式後，VPS 執行一次兩端探測：

```bash
cd ~/sol-follow
.venv/bin/python -B -m features.audit.execution_probe
```

只檢查既有冷卻、主網 genesis 和 processed slot；不簽名／廣播，也不刪除冷卻檔。輸出僅含 hostname，不含路徑或 key。兩端 `read-probe-ok` 仍須以後續真實訂單的 ACK 驗證送單能力。

離線比較本地多筆交易：

```bash
.venv/bin/python -B -m features.audit.execution_audit --hours 24 --limit 20
```

明確要求補查 finalized block 的排序：

```bash
.venv/bin/python -B -m features.audit.execution_audit --hours 24 --limit 20 --resolve
```

`--resolve` 最多處理最新 20 筆、40 個不同 block；使用 getBlock 的 signatures-only 回覆，跨訂單共用相同 block。沒有自動排程、不加入買入路徑。未知資料維持 null，查詢失敗保留安全原因。

`source_index`／`buy_index` 是各自整個 block 的零起始索引。只有 source 和 buy 同 slot 才計算 `same_slot_index_delta`；跨 slot 的 index 不可直接相減。ACK winner 不能證明是該 RPC 把交易送進 leader，也不能代替上鏈 slot。

## 2026-11-12 歷史樣本

下表來自使用者提供的四份 VPS audit，索引用 finalized getBlock signatures 核對；最後一筆使用已保存的 finalized block。這些是修改前、不同版本的觀測，不是本次優化的對照實驗。

| 買單簽名開頭 | source slot:index → buy slot:index | slot 差 | 接收→送出 ms | 送出→ACK ms | 首個 ACK |
|---|---|---:|---:|---:|---|
| 3PkomHiW | 466066210:10 → 466066213:12 | 3 | 324.173 | 102.644 | 舊 audit 未記錄 |
| 33keWYeH | 467181957:102 → 467181959:135 | 2 | 323.175 | 98.503 | 舊 audit 未記錄 |
| 5ktGA2BS | 468110520:142 → 468110522:64 | 2 | 100.943 | 83.399 | 舊 audit 未記錄 |
| 3rFbvRu8 | 468479198:71 → 468479199:534 | 1 | 72.946 | 95.142 | primary；fallback RpcError |

四筆均未與來源同 slot；最後一筆上鏈但滑點失敗。最後一筆的 fallback 在 0.156 ms 內失敗，舊 audit 沒有具體原因，不能追溯判定是限流或冷卻。使用者在 VPS 做的單次 getGenesisHash 回覆 HTTP 200、正確主網 genesis，只證明探測當刻該讀取可用。

## 本地寫入調整

create 的訂單、來源、路由、dev watch 與 marker 合併到一次 FULL transaction。Executor 發現完整預約後跳過重複初始化；舊訂單及其他入口仍保留初始化路徑。這將上述預約／初始化的三次 commit 減為一次。

已簽名交易仍以 FULL durability 落盤後才送出，保留未知送單結果的恢復能力。新增 `initialize_ms`、`signature_ready_ms`、`signed_journal_ms` 分開量測初始化、簽名完成與持久化；既有 cumulative timing 不改起點。本地測試只能證明寫入減少及恢復語意，實際 73 ms 降多少需要部署後多筆 VPS audit。

## Blockhash 刷新間隔的唯讀測量

```bash
.venv/bin/python -B -m features.audit.blockhash_probe
```

對設定中的不同送單端點各取一次 confirmed blockhash，再在 1、3、5、10、20、30、45、60、90、120 秒檢查 isBlockhashValid 與剩餘 block height。失效或端點錯誤後停止該端點；遇既有冷卻或 HTTP/RPC 錯誤不重試。不簽名、不送單、不改服務快取或冷卻檔案，只輸出 hostname 和安全錯誤欄位。`--max-age 45` 可縮短觀測。最多每端點 23 個 RPC，並非持續監控。

2026-11-30 本機僅配置公開主網端點的單次樣本：

| 快取年齡（秒） | context slot 差 | 剩餘 blocks | 鏈上有效 |
|---|---:|---:|---|
| 1.140 | 5 | 144 | 是 |
| 3.140 | 15 | 135 | 是 |
| 5.140 | 25 | 125 | 是 |
| 10.125 | 49 | 101 | 是 |
| 20.125 | 98 | 51 | 是 |
| 30.125 | 147 | 3 | 是 |
| 45.250 | 217 | -67 | 否 |

這只能把該樣本失效時間定位在 30.125–45.250 秒之間，不能當成安全刷新間隔或 Alchemy/VPS 測量。服務現有預設 TTL 5 秒、最大 slot 差 32；用真實 BlockhashCache.pick 重播前四筆年齡與 slot 差，結果為允許、允許、拒絕、拒絕。Probe 的政策估計用 confirmed context；實際 processed head 可能更前，因而更早拒絕。

依使用者後續要求，Python 設定及 Node 預設刷新已改為 3000 ms，設定範圍為 250–3000 ms；TTL 5000 ms、32 slots 上限、交易期間暫停與原有冷卻保護不變。每小時正常定時刷新由 3600 降至約 1200 次，減少約 67%。既有 `.env` 或服務環境的 `SOL_BLOCKHASH_REFRESH_MS=1000` 會覆蓋新預設，部署時需改為 3000。這不調慢入金歷史查詢。

57 個設定及 SDK 快取測試通過；包含 3 秒刷新失敗仍可用未過期快取、超過 5 秒拒絕使用。這不是 Alchemy 限流壓測：本機沒有配置 Alchemy；實際 429 必須在 VPS 正常負載下觀測。長時間冷卻仍可能超過 TTL，延長刷新不能保證消除 429。

同步程式、更新環境設定並重啟後，先核對設定，再在正常入金負載下觀察至少 10 分鐘（不另加 RPC 壓測）：

```bash
cd ~/sol-follow
.venv/bin/python -B -c "from share_common.config import load; c=load(); print({'refresh_ms':c.blockhash_refresh_ms,'ttl_ms':c.blockhash_cache_ttl_ms})"
journalctl -u sol-follow.service --since '10 minutes ago' --no-pager | grep -Ei 'RPC 429|endpoint-cooling|blockhash-cache-miss|\[SOL\] health'
```

CLI 的設定不保證與 systemd 的環境相同，服務環境若有 override 也要更新。檢查 Alchemy 429／冷卻次數及 blockhash miss；同時保留 public 的紀錄，避免把它誤算成 Alchemy。沒有 429 只證明該觀測窗口，不能代表尖峰不會再觸發限流。
