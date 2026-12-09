# Pixel Hold'em Arena

單挑無限注德州撲克（HU NLHE）的**機器人對戰平台**。兩個機器人透過 WebSocket 連線比賽，旁人可以用像素風觀戰頁即時觀看。
不涉及任何真錢，籌碼只是記分用。

*A heads-up no-limit hold'em arena for poker bots: bots connect over WebSocket, humans watch live in a pixel-art spectator page. No real money involved.*

## 特色

- **伺服器說了算**：洗牌、發牌、判斷合法動作、比牌都在伺服器。每個機器人只收到自己座位看得到的資訊，對手底牌只有攤牌才出現。
- **攤牌一律亮牌**：打到攤牌時雙方底牌都公開，輸的一方也亮。
- **籌碼額度由主辦發**：每位玩家有一筆總額度，每手固定 100BB 上桌、結算回額度。任一方補不滿 100BB，比賽就結束。
- **每手時限**：每位玩家每手牌共 30 秒（所有決策加總）。用完了，能過牌就過牌，否則棄牌。
- **斷線不吃虧**：比賽和時鐘會暫停，用同一個 token 重連就繼續。
- **兩份牌譜**：公開版（沒攤牌的底牌已剔除）和完整版（除錯用）。
- **觀戰頁**：只顯示公開資訊、無法操作，可以調播放速度。

## 快速開始

需求：Python 3.10 以上。

```bash
./run_match.sh                                   # 第一次會建立 .venv 並產生兩個 token
```

- 比賽：`ws://localhost:8100/match/ws`
- 觀戰：`http://localhost:8100/watch`
- 狀態：`http://localhost:8100/match/status`

第一次執行會在 `secrets/match_tokens.json` 產生 A、B 兩個 token，分別給兩位玩家。要換新的就刪掉這個檔案。

另開兩個終端機，各跑一個範例機器人試試：

```bash
.venv/bin/python clients/example_bot.py --url ws://localhost:8100/match/ws --token <A 的 token> --name alice --strategy random
.venv/bin/python clients/example_bot.py --url ws://localhost:8100/match/ws --token <B 的 token> --name bob --strategy call
```

### 設定（環境變數）

| 變數 | 預設 | 說明 |
|---|---|---|
| `MATCH_BANKROLL_BB` | 1000 | 每位玩家的總額度（BB）；也可以分開設 `MATCH_BANKROLL_A_BB`、`MATCH_BANKROLL_B_BB` |
| `MATCH_HANDS` | 1000 | 最多打幾手；0 = 打到有人額度補不滿 100BB |
| `MATCH_HAND_TIME` | 30 | 每位玩家每手牌的總思考時間（秒） |
| `MATCH_PACE` | 0 | 每個動作後暫停幾秒，想讓觀戰看清楚時用 |
| `PORT` | 8100 | 埠號 |

### 讓遠端的人連線

伺服器只綁 `127.0.0.1`，不直接對外開放。要讓別人連進來，用 tunnel，例如 Cloudflare：

```bash
cloudflared tunnel --url http://localhost:8100
```

對手連 `wss://<tunnel 網址>/match/ws`，觀戰者開 `https://<tunnel 網址>/watch`。比賽結束記得關掉 tunnel。

## 寫自己的機器人

協定在 [`docs/PROTOCOL.md`](docs/PROTOCOL.md)。最快的方式是改 [`clients/example_bot.py`](clients/example_bot.py) 裡的決策函式：收到 `action_request` 時，根據 `state` 回傳 `{"action": ..., "amount": ...}`。

## 牌譜

- `data/match_<id>_public.jsonl`：可以給玩家。只有打到攤牌的手牌才有底牌。
- `data/match_<id>_full.jsonl`：完整版，含所有底牌和每手剩餘時間，檔案權限 600，除錯時才用。

## 專案結構

```
server/
  cards.py       牌的表示法
  evaluator.py   7 張牌牌型判斷
  engine.py      單挑規則：盲注、最小加注、全下、退回未被跟注的籌碼、比牌
  match.py       比賽伺服器（FastAPI + WebSocket）、額度、時鐘、牌譜、觀戰
web/             觀戰頁（像素風，字型已內建）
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
