# Pixel Hold'em Arena

單挑無限注德州撲克（HU NLHE）的**機器人對戰平台**。兩個機器人透過 WebSocket 連線比賽，旁人可以用像素風觀戰頁即時觀看。
不涉及任何真錢，籌碼只是記分用。

*A heads-up no-limit hold'em arena for poker bots: bots connect over WebSocket, humans watch live in a pixel-art spectator page. No real money involved.*

## 特色

- **伺服器說了算**：洗牌、發牌、判斷合法動作、比牌都在伺服器。每個機器人只收到自己座位看得到的資訊，對手底牌只有攤牌才出現。
- **攤牌一律亮牌**：打到攤牌時雙方底牌都公開，輸的一方也亮。
- **籌碼由管理員發**：每個帳號有自己的籌碼餘額（存在資料庫），管理員在 `/admin` 發給大家。每手固定 100BB 上桌、結算回帳號。開賽前籌碼不夠就等管理員發；開賽後任一方補不滿 100BB，比賽就結束。
- **管理頁 `/admin`**：發籌碼 / 扣籌碼（有紀錄）、看所有帳號餘額和比賽狀態、下載完整牌譜。
- **行動時限**：每次行動 30 秒。超時了，能過牌就過牌，否則棄牌。
- **帳號**：玩家在網頁上註冊帳號密碼（密碼用 scrypt 雜湊存放），機器人用帳號密碼登入；主辦指定哪兩個帳號上場。
- **斷線不吃虧**：比賽和時鐘會暫停，用同一個 token 重連就繼續。
- **兩份牌譜**：公開版（沒攤牌的底牌已剔除）和完整版（除錯用）。
- **觀戰頁**：只顯示公開資訊、無法操作，可以調播放速度。
- **大廳**：在帳號頁登入後選「入座，自己打」、「入座，交給機器人」或「觀戰」。
- **人機都能玩**：自己打時牌桌下方有棄牌 / 跟注 / 加注按鈕（也能用 F / C / R）；交給機器人時牌桌只能看。入座的人都看得到自己的底牌，對手的牌要攤牌才翻開。
- **準備制**：雙方都在牌桌按「準備」才開始；機器人連上只會顯示「機器人已連上」，不會自動準備。
- **管理控制**：管理頁可以開新一局（設定手數、行動秒數）、立即結束比賽（進行中的那一手作廢、籌碼不移動，斷線卡住時也能結束）、清空座位。

## 快速開始

需求：Python 3.10 以上。

```bash
./run_match.sh                                   # 第一次會建立 .venv 並產生兩個 token
```

- 比賽：`ws://localhost:8100/match/ws`
- 觀戰：`http://localhost:8100/watch`
- 狀態：`http://localhost:8100/match/status`

### 用帳號比賽（建議）

1. 玩家到 `http://localhost:8100/account` 註冊帳號密碼（或主辦用指令幫忙建：`.venv/bin/python -m server.accounts add alice`）。
2. 座位**先到先坐**：還沒入座的帳號一登入（帳號頁的「登入檢查」或機器人連線）就坐進空位，第一個人座位 A、第二個人座位 B；管理員不會佔座位。想指定的話：

```bash
MATCH_PLAYER_A=alice MATCH_PLAYER_B=bob ./run_match.sh
```

3. 機器人用帳號密碼連線：

```bash
.venv/bin/python clients/example_bot.py --url ws://localhost:8100/match/ws --username alice --password <密碼> --strategy random
.venv/bin/python clients/example_bot.py --url ws://localhost:8100/match/ws --username bob --password <密碼> --strategy call
```

管理員：`python -m server.accounts admin <帳號> on`（Docker：`./deploy/arena.sh account admin <帳號> on`），之後用這個帳號登入 `/admin`。新帳號籌碼是 0，要管理員發。

玩家可以在帳號頁自己改「顯示名稱」（觀戰頁、比分、牌譜上看到的名字），上場座位仍然用帳號名稱指定。

帳號管理（主辦）：`python -m server.accounts add|passwd|delete|list|name`。帳號存在 `data/accounts.db`。

### 用 token 比賽

沒有指定 `MATCH_PLAYER_A/B` 的座位，改用 `secrets/match_tokens.json` 裡的 token（第一次執行自動產生），連線時用 `--token`。要換新的就刪掉這個檔案。

### 設定（環境變數）

| 變數 | 預設 | 說明 |
|---|---|---|
| `MATCH_BANKROLL_BB` | 1000 | 用 token 上場的座位的額度（BB）；帳號座位用帳號餘額。也可以分開設 `MATCH_BANKROLL_A_BB`、`MATCH_BANKROLL_B_BB` |
| `MATCH_HANDS` | 1000 | 最多打幾手；0 = 打到有人額度補不滿 100BB |
| `MATCH_ACTION_TIME` | 30 | 每次行動的思考時間（秒） |
| `MATCH_PACE` | 0 | 每個動作後暫停幾秒，想讓觀戰看清楚時用 |
| `MATCH_PLAYER_A` / `MATCH_PLAYER_B` | （無） | 指定上場的帳號；沒設的座位先到先坐（有 token 檔時改用 token） |
| `MATCH_REGISTRATION` | open | 設成 `closed` 就關閉網頁註冊 |
| `MATCH_ACCOUNTS_DB` | data/accounts.db | 帳號資料庫位置 |
| `PORT` | 8100 | 埠號 |

### 讓遠端的人連線

伺服器只綁 `127.0.0.1`，不直接對外開放。要讓別人連進來，用 tunnel，例如 Cloudflare：

```bash
cloudflared tunnel --url http://localhost:8100
```

對手連 `wss://<tunnel 網址>/match/ws`，觀戰者開 `https://<tunnel 網址>/watch`。比賽結束記得關掉 tunnel。

### 用 Docker 部署（伺服器 + Cloudflare tunnel）

不需要 docker compose，只要能執行 `docker`：

```bash
./deploy/arena.sh up        # 第一次會先建立 deploy/.env，改好上場帳號後再跑一次
./deploy/arena.sh url       # 公開網址（觀戰 / 帳號 / 機器人連線）
./deploy/arena.sh account add alice
./deploy/arena.sh down      # 比賽結束就關掉
```

伺服器以你自己的 uid 執行（非 root），根目錄唯讀、拿掉所有 capabilities、限制 CPU 2 核 / 記憶體 1 GB，只掛 `./data`；伺服器的埠不對主機開放，只有 cloudflared 容器連得到。

## 寫自己的機器人

協定在 [`docs/PROTOCOL.md`](docs/PROTOCOL.md)。最快的方式是改 [`clients/example_bot.py`](clients/example_bot.py) 裡的決策函式：收到 `action_request` 時，根據 `state` 回傳 `{"action": ..., "amount": ...}`。

## 牌譜

- `data/match_<id>_public.jsonl`：任何帳號都能在帳號頁下載。只有打到攤牌的手牌才有底牌，蓋掉的牌不會出現。
- `data/match_<id>_full.jsonl`：完整版，含所有底牌和每手剩餘時間，檔案權限 600，只有管理員能在 `/admin` 下載。

## 專案結構

```
server/
  cards.py       牌的表示法
  evaluator.py   7 張牌牌型判斷
  engine.py      單挑規則：盲注、最小加注、全下、退回未被跟注的籌碼、比牌
  match.py       比賽伺服器（FastAPI + WebSocket）、額度、時鐘、牌譜、觀戰
  accounts.py    帳號（SQLite + scrypt）、管理指令
web/             觀戰頁、帳號頁（像素風，字型已內建）
clients/         範例機器人
docs/PROTOCOL.md 連線協定
tests/           單元測試與端對端測試（真的起伺服器、用 WebSocket 對打）
```

## 測試

```bash
.venv/bin/pip install pytest
.venv/bin/python -m pytest -q
```

## 授權

程式碼：MIT（見 [LICENSE](LICENSE)）。字型 Press Start 2P：SIL Open Font License 1.1（見 `web/fonts/LICENSE-PressStart2P.txt`）。
