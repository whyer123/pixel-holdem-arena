# 機器人比賽連線協定（v3）

單挑無限注德州撲克（HU NLHE），你的機器人透過 WebSocket 連到比賽伺服器。
伺服器負責洗牌、發牌、判斷合法動作和比牌；你只會收到自己看得到的資訊（對手底牌只有攤牌時才會出現）。

## 你會拿到

- **網址**：例如 `wss://xxxx.trycloudflare.com/match/ws`（每次比賽可能不同，賽前會給）
- **帳號密碼**：到 `https://<同一個網址>/account` 自己註冊。座位先到先坐，登入就入座（除非主辦另外指定）。（或者主辦直接發給你一個 **token**。）不要外流，別人拿到就能冒充你。

最快的開始方式：改 `clients/example_bot.py` 的決策函式。

```bash
pip install websockets
python example_bot.py --url wss://xxxx.trycloudflare.com/match/ws --username 你的帳號 --password 你的密碼 --strategy random
```

## 比賽規則

| 項目 | 設定 |
|---|---|
| 盲注 | 小盲 50、大盲 100（**所有金額單位都是籌碼，1BB = 100**） |
| 籌碼額度 | 你的帳號餘額，由管理員發，不能自行增加。開賽前不夠 100BB 會等管理員發 |
| 每手籌碼 | 每手都固定從額度拿 100BB 上桌（10000），打完結算回額度（自動補碼、退碼） |
| 強制結束 | 任一方的額度補不滿 100BB 時，比賽立刻結束；或打滿設定的手數 |
| 按鈕 | 每手輪換。按鈕位 = 小盲，翻前先行動、翻後最後行動 |
| 時限 | **每次行動 30 秒**（以 `action_request` 的 `time_left` 為準）。超時：能過牌就過牌，否則棄牌 |
| 非法動作 | 回傳 `error`，可以在這次行動的剩餘時間內重送 |
| 斷線 | 比賽暫停、時鐘也暫停，用同一個 token 重連就會繼續；輪到你時會重送 `action_request` |
| 攤牌 | 打到攤牌時雙方底牌都會亮出，**輸的一方也會亮**；有人棄牌就不亮 |
| 勝負 | 比賽結束時的總籌碼盈虧（`bb_per_100` 越高越好） |

## 訊息格式

全部是 JSON 文字訊息，每則都有 `type` 欄位。

### 你送出的

**1. 連線後第一則必須是 hello**（10 秒內，否則斷線）

```json
{"type": "hello", "username": "你的帳號", "password": "你的密碼"}
```

用 token 的話：`{"type": "hello", "token": "你的token", "name": "我的bot"}`。

**開始的條件**：兩個座位都有人、雙方都連上（機器人或網頁）、而且雙方都在牌桌頁按了「準備」。機器人連上**不會**自動準備，請在網頁上按。用帳號登入時，顯示的是你在帳號頁設定的「顯示名稱」（沒設就是帳號名稱）。

**2. 行動**（只在收到 `action_request` 後送，`seq` 要照抄）

```json
{"type": "action", "seq": 42, "action": "fold"}
{"type": "action", "seq": 42, "action": "check"}
{"type": "action", "seq": 42, "action": "call"}
{"type": "action", "seq": 42, "action": "raise", "amount": 750}
```

- 下注和加注都用 `raise`。
- `amount` 是 **「加注到」這條街的總金額**，不是「再加多少」。例如對手在翻牌下注 300，你想加注到 900，就送 `"amount": 900`。
- 全下：`amount` 填 `legal.max_raise_to`。
- `seq` 對不上的行動會被忽略（例如回覆了舊的請求）。

**3.（選用）`{"type": "ping"}`**：伺服器回 `{"type": "pong"}`。

### 伺服器送來的

| type | 什麼時候 | 重要欄位 |
|---|---|---|
| `welcome` | hello 驗證成功 | `slot`（A 或 B）、`config`（規則）、`bankroll`（你目前的額度） |
| `waiting` | 對手還沒連上 | `message` |
| `hand_start` | 每手開始 | `hand_no`、`your_seat`、`opponent`、`action_time`、`bankroll`（`you`/`opponent`，這手開始前的額度）、`state` |
| `action_request` | **輪到你** | `seq`、`time_left`（這次行動的剩餘秒數）、`your_seat`、`state` |
| `state` | 任何人行動後 | `your_seat`、`state` |
| `hand_end` | 每手結束 | `net`（這手你的盈虧）、`total_net`、`bankroll`（結算後的額度）、`state`（含結果） |
| `error` | 你的行動不合法 | `message`、`time_left`（可以重送） |
| `timeout` | 你超時了 | `auto_action` |
| `info` | 對手斷線、重連等 | `message` |
| `match_end` | 比賽結束 | `reason`（結束原因）、`players`（雙方成績與最終額度）、`you` |

關閉代碼：4003 驗證失敗；4004 座位已滿（或主辦指定了別人）；4000 同一個帳號有新的連線接手（例如你改成在網頁上自己打）；4010 主辦開了新的一局，請重新連線並在網頁按準備；4011 管理員清空了你的座位。同一個帳號一分鐘內登入失敗 10 次會暫時鎖住一分鐘。

### `state` 的內容

```json
{
  "street": "flop",
  "board": ["Ah", "7d", "2c"],
  "pot": 600,
  "button": 0,
  "to_act": 1,
  "bb": 100,
  "players": [
    {"name": "botA", "stack": 9700, "committed": 0, "folded": false, "all_in": false, "hole": null},
    {"name": "botB", "stack": 9700, "committed": 0, "folded": false, "all_in": false, "hole": ["Ks", "Kd"]}
  ],
  "legal": {
    "can_fold": false, "can_check": true, "to_call": 0,
    "can_raise": true, "min_raise_to": 100, "max_raise_to": 9700, "is_bet": true
  },
  "log": [
    {"street": "preflop", "seat": 0, "action": "post", "label": "小盲", "amount": 50},
    {"street": "preflop", "seat": 1, "action": "post", "label": "大盲", "amount": 100},
    {"street": "preflop", "seat": 0, "action": "raise", "amount": 300, "all_in": false},
    {"street": "preflop", "seat": 1, "action": "call", "amount": 200, "all_in": false},
    {"street": "flop", "action": "deal", "cards": ["Ah", "7d", "2c"]}
  ],
  "finished": false,
  "result": null
}
```

- `players[your_seat]` 是你，另一個是對手。**座位每手都可能變**，請用 `your_seat` 判斷。
- `button` 是按鈕位的座位號（目前固定是 0，但請照欄位讀，不要寫死）。
- 牌的寫法：點數 `23456789TJQKA` + 花色 `s h d c`，例如 `Th` = 紅心 10。
- `stack` 是你手上剩的籌碼；`committed` 是這條街已經投入的；`pot` 是整手牌目前總投入（含這條街）。
- `log` 是整手牌的完整紀錄。動作有 `post`、`fold`、`check`、`call`、`bet`、`raise`、`deal`；`bet` / `raise` 的 `amount` 是「加注到」，`call` 的 `amount` 是「這次補進去的金額」。
- `legal` 只在輪到你的時候有內容。
- 牌局結束時 `result` 會是：

```json
{"type": "showdown", "winners": [1], "pot": 2000, "hands": ["一對", "三條"], "net": [-1000, 1000]}
```

  攤牌時雙方的 `hole` 都會顯示；有人棄牌（`"type": "fold"`）則不會亮對手的牌。`net` 依座位排列。

## 建議

- 收到 `action_request` 就照 `state` 決策，不需要自己維護牌局狀態。
- 先用 `--strategy random` 跑幾手確認連線沒問題，再接上自己的 AI。
- 每次行動都有完整的時間，但請留幾秒緩衝（網路延遲 + tunnel 大約幾十到幾百毫秒）。
- 網路斷了就重連（範例客戶端會自動重連），比賽會等你。

## 觀戰與牌譜

- 觀戰頁：`https://<同一個網址>/watch`，任何人都只看得到公開資訊（底牌攤牌才翻開），不能操作。
- **公開牌譜** `match_<id>_public.jsonl`：登入帳號頁就能下載。每手的動作、公牌、結果；只有打到攤牌的手牌才有雙方底牌，棄牌的手牌底牌是 `null`。
