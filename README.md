# 美股板塊輪動簡報｜GitHub Actions 版

每日由外部 cronjob 觸發 `workflow_dispatch`，在 GitHub Actions 抓行情、算相對強弱與量價信號、
生文字版簡報，並推送到 Discord。排程刻意**不在** workflow 裡（`on:` 只有 `workflow_dispatch`），
因為每日觸發由外部 cronjob 負責。

## 流程

```
build-data        抓 OHLCV（Yahoo → Nasdaq → Stooq 降級鏈）
                  → data/live_input.json（含 data_quality）
render-publish    render_brief.py → brief.txt
                  ai_analysis.py  → brief-final.txt（AI 第二意見，失敗自動降級）
                  post_to_discord.py → Discord
notify-failure    前面任一 job 失敗 → 發一條「本輪沒有簡報」的提醒
```

## 快速開始

```bash
# 本機跑一次（.cache 会把抓到的日線存 60 天，重複渲染不再打網路）
python3 scripts/build_market_data.py --output data/live_input.json --cache-dir .cache
python3 scripts/render_brief.py --input data/live_input.json --output output/brief.txt
python3 scripts/ai_analysis.py --data data/live_input.json \
        --brief output/brief.txt --output output/brief-final.txt   # 沒金鑰會原樣輸出
pip install -r requirements-dev.txt && python -m pytest -q          # 24 個測試，不打網路
```

需要的 Secrets：

| Secret | 用途 | 沒設定的結果 |
|---|---|---|
| `DISCORD_WEBHOOK_URL` | 推送簡報 | 不推送，但在行動頁摘要標明「未推送」 |
| `NVIDIA_API_KEY` | AI 第二意見 | 自動降級，只出規則引擎簡報 |

## 目錄

```
config/assets.yaml       大類資產群、symbol → assetclass 對映
config/sectors.yaml      核心/主題板塊定義、category、dedup_group（相關性去重保底分組）
config/thresholds.yaml   所有門檻、來源鏈與時間預算、資金流向判定門檻
scripts/providers.py     來源降級鏈 + 併發抓取 + 熔斷 + 時間預算 + 快取
scripts/volume_analyzer.py  量價/OBV 計算（純計算，不做網路）
scripts/build_market_data.py  抓取 → 相對強弱 → 資料品質 → live_input.json
scripts/generate_narrative.py 規則引擎文案（headline / macro_headline / interpretation）
scripts/render_brief.py  Jinja2 渲染文字版簡報
scripts/ai_analysis.py   NVIDIA NIM 獨立第二意見（任何失敗都降級）
scripts/post_to_discord.py  Discord webhook（embed / plain / file）
templates/brief.j2       版面
tests/                   24 個離線測試，守著修過的 bug 不回來
```

## 欄位口徑（重要）

**簡報上的表格固定六欄**：名稱 / 代碼 / 漲幅 / 5日 / 20日 / 動作。
手機上約 37 個字元寬就會折行（實測：六欄 37 寬、九欄 60 寬會整段移位），所以不加欄位。

| 簡報欄位 | 意義 |
|---|---|
| 漲幅 | **相對 SPY** 的單日超額報酬（數字） |
| 5日 | 短期狀態詞（轉強/輪入/鈍化/整理/轉弱） |
| 20日 | 中期狀態詞（強勢/改善/中性/偏弱/弱勢） |
| 動作 | 由短期×中期推導的觀察標籤 |
| 連續性 | 連續**跑贏 SPY** 的天數，不是連續上漲 |

`live_input.json` 裡每一列都還有這些**未列印**的欄位，AI 第二意見與除錯讀的是它們：
`絕對`（本身單日漲跌）、`5日`/`20日` 的**數值**（相對 SPY 超額）、`短期`/`中期`（狀態詞）、
`_day_rel`/`_rel5`/`_rel20`/`_raw_day`（原始小數）。

廣度（幾升幾跌）一律用「絕對」計數；結構（誰領漲）用「相對」。舊版把兩者混用，
所以出現過「防禦避險」標題旁邊印「核心板塊擴散（9升/2跌）」的自相矛盾。

## 資料來源與降級

`config/thresholds.yaml → sources`：

- `order: [yahoo, nasdaq, stooq]`。本機實測：Nasdaq 單檔常要 8–11 秒且偶發 read timeout，
  Yahoo 帶瀏覽器 UA 約 1 秒。
- **Yahoo 需要瀏覽器 `User-Agent`**：用預設 UA 打 `query1.finance.yahoo.com/v8/finance/chart/SPY`
  會回 **404**，帶 UA 回 200 與 64 根日線。「Yahoo 連不好」很多时候是表頭問題，不是斷線。
- **HTTP 200 但沒有這個標的**（Nasdaq 對 `IBIT` 就是 `rows=0`）視為「來源缺檔」，
  立刻換下一個來源，不重試。
- **429 / 5xx / 逾時是暫時性失敗**：同一個來源退避＋抖動後重試（讀 `Retry-After`），
  並計入熔斷計數。舊版把 429 當成「無此標的」直接換來源，實測一次併發就讓
  `BOTZ/CIBR/DBC/ARKG/ARKQ/ARKX/ASHR/FINX` **8 檔全軍覆沒**（同一批依序單抓卻全部成功）。
- 第一輪失敗的標的會**依序補抓第二輪**（錯開 rate-limit 窗口）；修完兩次連跑都是 48/48。
- 某來源連續 `circuit_breaker_errors` 次失敗 → 熔斷，後續標的直接用備援來源。
- 全域 `global_budget_seconds`（預設 360s）：超過就用已抓到的資料出報，缺的寫進 `data_quality`。
  舊版 30s timeout × 3 次重試 × 47 檔的最壞情況會把整個 job 拖爆。現在實際耗時 **8～9 秒**。
- `max_workers` 預設 3：實測 4 個以上容易把 Yahoo 打到 429，反而更容易掉檔。
- 跨來源時最後交易日可能不同（例如 Nasdaq 的 SPY 停在 11-25、Yahoo 的 IBIT 到 11-27）：
  較新的來源會被截到基準日；落後基準超過 `cross_source_max_date_gap_days` 的標的會被排除。

`HDRO`（氫能）與 `FIVG`（5G通訊）已整個移除：Yahoo 404、Nasdaq rows=0、Stooq 無 CSV，
三個來源都查無歷史資料，留著只會每天產生缺檔噪音。
`sources.known_unavailable` 這個機制保留：之後再遇到這種標的，先列進去可省掉每天的重試，
決定放棄時再從 `config/sectors.yaml` 與 `config/assets.yaml` 移除。

## 資料品質看得見

`live_input.json` 的 `data_quality` 區塊 + 簡報開頭的「🧾 本次資料狀況」+ 行動頁的
「📦 資料品質」摘要，會列出：缺檔、日期對齊排除、相關性去重移除、大類群缺少、
預算跳過、抓取耗時、各來源使用了幾檔。

`report_date` 距今超過 `report.max_report_age_days`（預設 4 天）時，build 会以退出碼 3 中止，
避免休市日照樣生一份「看起來像今天」的簡報。真的要在休市日出報就加 `--allow-stale`。

## AI 第二意見（只要結論）

`ai_analysis.py` 把純數據（不含規則引擎結論、不含 `_` 開頭內部欄位）送給 NVIDIA NIM
（OpenAI 相容介面、streaming、thinking）。

**輸出被硬性限制成四行結論**，因為數據表格就在下面，AI 不需要復述：

```
🤖 AI 獨立分析（第二意見）：
- 市場定性：…
- 資金態度：…
- 強弱結論：…
- 風險與觀察：…
```

| 參數 | 預設 | 說明 |
|---|---|---|
| `--max-lines` / `AI_MAX_LINES` | 4 | 最多幾行 |
| `--max-line-chars` / `AI_MAX_LINE_CHARS` | 60 | 每行上限（含「- 標籤：」，兼顧手機寬度） |
| `--max-total-chars` / `AI_MAX_TOTAL_CHARS` | 260 | 整段上限 |
| `--max-tokens` | 4096 | 生成上限（舊版 16384 對四行結論是浪費） |

四道後處理守門（模型不聽話時仍保證長度與內容合規）：丟掉自帶標題行 → 過濾引用了
數據中沒有的指標（均線/大盤點位/殖利率/VIX 現值/新聞事件）→ 拿掉括號內列了兩個以上
項目的「羅列」→ 合併被拆開的子條列、依句讀截斷並清除沒閉合的括號。
實測：同一份 11-27 的 AI 輸出 **1086 字元 → 192 字元**，簡報總長 5523 → 3432。

未設 `NVIDIA_API_KEY` / 沒裝 openai / 連線失敗 / 401/402/403/404 / 限流 / 過濾後太短
→ 一律降級（退出碼 0，工作流不紅燈），行動頁會標明「AI 第二意見本次未啟用」。

## Discord

`post_to_discord.py`，預設 `--mode embed`：

- 舊版 `MAX_EMBEDS=10` 會**靜默丟掉**排不進去的區塊（11-25 那份簡報切出 17 個 section，
  太空/國防、元宇宙、水資源、連續性、交易解讀、風險提示全部不見）。
  現在超過 10 個 embed 會自動分成多則訊息，永不靜默截斷。
- 表格段落保留 ```text 圍欄，在 Discord 裡是等寬字體，才不會歪掉。
- webhook 從環境變數 `DISCORD_WEBHOOK_URL` 讀取，不放在命令列（避免 secret 進程序參數）。
- 另有 `--mode file`（上傳完整文字檔）與 `--fail-note`（失敗提醒）。

## 排程（外部 cronjob）

workflow 本身不加 `on.schedule`。外部排程呼叫的方式（用 GitHub App/ PAT 皆可）：

```bash
curl -X POST \
  -H "Authorization: Bearer $GITHUB_TOKEN" \
  -H "Accept: application/vnd.github+json" \
  https://api.github.com/repos/<owner>/<repo>/actions/workflows/run-brief.yml/dispatches \
  -d '{"ref":"main"}'
```

建議在美股收盘後、隔日亞洲盤前觸發（UTC 01:00–01:30，即台北 09:00–09:30 左右），
避開來源當日資料尚未收盤的時段。GitHub 自己的 schedule 在高峰時段會延遲甚至跳過，
用外部 cron 打 dispatch 反而比較可控 —— 這也正是現在的做法。

## 已知限制

- 漲幅類數字全部是「相對 SPY」，不是絕對報酬；大盤整體漲跌要看「絕對」欄與廣度。
- `VIXY` 是期貨 ETN，有展期損耗，只用它的變動方向，別用它的水準。
- 相關性去重會移除高度共線的主題（例如 SOXX/SMH 相關性 0.99，留 20 日動能較強的一檔）；
  `sectors.yaml` 的 `dedup_group` 保證同一子題材不會被全部移除。
- 簡報與所有解讀僅反映相對表現與量價跡象，不構成投資建議。
