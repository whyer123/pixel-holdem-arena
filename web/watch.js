// Spectator view for the bot match. Read-only: it never sends game messages.
// Slot A is always drawn at the bottom, slot B at the top, whatever engine seat they hold.
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);

  // ---------- pixel bitmaps (same art as the practice table) ----------
  const SUITS = {
    s: ["...#...", "..###..", ".#####.", "#######", "#######", "...#...", "..###.."],
    h: [".##.##.", "#######", "#######", "#######", ".#####.", "..###..", "...#..."],
    d: ["...#...", "..###..", ".#####.", "#######", ".#####.", "..###..", "...#..."],
    c: ["..###..", "..###..", "##.#.##", "#######", "##.#.##", "...#...", "..###.."],
  };
  const CHIP = ["..####..", ".#wwww#.", "#w#ww#w#", "#ww##ww#", "#ww##ww#", "#w#ww#w#", ".#wwww#.", "..####.."];
  const BOT_FACE = ["....##....", "....##....", ".########.", ".#oooooo#.", ".#o#oo#o#.", ".#oooooo#.", ".#o####o#.", ".########.", "..#....#..", ".###..###."];
  function bitmap(rows, colors) {
    const h = rows.length, w = rows[0].length;
    let r = "";
    rows.forEach((row, y) => [...row].forEach((ch, x) => {
      if (ch !== ".") r += `<rect x="${x}" y="${y}" width="1.02" height="1.02" fill="${colors[ch]}"/>`;
    }));
    return `<svg viewBox="0 0 ${w} ${h}" xmlns="http://www.w3.org/2000/svg">${r}</svg>`;
  }
  const suitSvg = (s) => bitmap(SUITS[s], { "#": "currentColor" });
  const chipSvg = bitmap(CHIP, { "#": "#000", w: "#ffcc3d" });
  document.querySelector(".avatar.b0").innerHTML = bitmap(BOT_FACE, { "#": "#000", o: "#8fd3ff" });
  document.querySelector(".avatar.b1").innerHTML = bitmap(BOT_FACE, { "#": "#000", o: "#ffb38a" });

  const RANK_TXT = { T: "10" };
  const isRed = (c) => c[1] === "h" || c[1] === "d";
  function cardHtml(code, cls = "") {
    if (!code) return `<div class="card back ${cls}"></div>`;
    return `<div class="card ${isRed(code) ? "red" : "black"} ${cls}"><span class="rk">${RANK_TXT[code[0]] || code[0]}</span>` +
      `<span class="s-small">${suitSvg(code[1])}</span><span class="s-big">${suitSvg(code[1])}</span></div>`;
  }
  const miniCard = (c) => `<span class="mini ${isRed(c) ? "r" : "b"}">${RANK_TXT[c[0]] || c[0]}${suitSvg(c[1])}</span>`;
  const slot = () => `<div class="card slot"></div>`;

  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  // /table = a logged-in player's view from their own seat (their cards visible); /watch = public spectator view.
  const SEAT_MODE = location.pathname === "/table";
  let ME = null;                       // our slot in seat mode
  const bottom = () => ME || "A";
  const top = () => (bottom() === "A" ? "B" : "A");
  let BB = 100;
  const fmt = (chips) => (Math.round((chips / BB) * 10) / 10).toString();
  const signed = (v) => (v > 0 ? "+" : "") + v;
  const STREET_ZH = { preflop: "翻前", flop: "翻牌", turn: "轉牌", river: "河牌" };
  const ACT_ZH = { check: "過牌", call: "跟注", bet: "下注", raise: "加注到", fold: "棄牌" };

  // ---------- playback queue: bots act in milliseconds, so show each step for a moment ----------
  let stepMs = 700;
  const queue = [];
  let timer = null, latest = null;
  function enqueue(msg) {
    latest = msg;
    queue.push(msg);
    if (stepMs === 0 || queue.length > 40) { queue.length = 0; show(latest); return; }
    if (!timer) pump();
  }
  function pump() {
    const msg = queue.shift();
    if (!msg) { timer = null; return; }
    show(msg);
    const t = msg.table && msg.table.state;
    const hold = t && t.finished ? Math.max(stepMs * 2.5, 900) : stepMs;
    timer = setTimeout(pump, queue.length > 15 ? hold / 3 : hold);
  }
  const PLAY_MODE = SEAT_MODE && new URLSearchParams(location.search).has("play");
  if (PLAY_MODE) { stepMs = 0; $("speedBox").classList.add("hidden"); }   // a person playing sees every change at once
  document.querySelectorAll(".speed button").forEach((b) => b.onclick = () => {
    stepMs = +b.dataset.ms;
    document.querySelectorAll(".speed button").forEach((x) => x.classList.toggle("sel", x === b));
    if (stepMs === 0 && latest) { queue.length = 0; clearTimeout(timer); timer = null; show(latest); }
  });

  // ---------- socket ----------
  function connect() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    let session = null;
    if (SEAT_MODE) {
      session = sessionStorage.getItem("arena_session");
      if (!session) { location.href = "/account"; return; }
    }
    const ws = new WebSocket(`${proto}://${location.host}${SEAT_MODE ? "/match/seat" : "/match/watch"}`);
    ws.onopen = () => { if (SEAT_MODE) ws.send(JSON.stringify({ type: "hello", session })); };
    if (PLAY_MODE) connectPlay(session);
    ws.onmessage = (e) => {
      const m = JSON.parse(e.data);
      if (m.type !== "watch") return;
      lastWatch = m;
      if (m.you && ME !== m.you) {
        ME = m.you;
        $("badge").textContent = PLAY_MODE ? `入座：座位 ${ME}（自己打）` : `入座：座位 ${ME}（交給機器人）`;
        $("helpTitle").textContent = "入座說明";
        $("helpText").textContent = PLAY_MODE
          ? "你坐在下方，自己出手：輪到你時下方會出現按鈕（也可以用 F 棄牌、C 過牌/跟注、R 加注）。對手的牌要攤牌才會翻開。"
          : "你坐在下方，看得到自己的底牌；對手的牌要攤牌才會翻開。這個畫面只能看，出手由你的機器人負責。";
      }
      renderSeatPanel(m);
      enqueue(m);
    };
    ws.onclose = (e) => {
      if (SEAT_MODE && (e.code === 4003 || e.code === 4004)) {
        sessionStorage.removeItem("arena_session");
        $("offline").innerHTML = (e.code === 4003 ? "登入已過期" : "你沒有入座") + '<br><small><a href="/account" style="color:var(--gold)">回帳號頁重新登入</a></small>';
      }
      $("offline").classList.remove("hidden");
    };
  }

  // ---------- seat panel: who is seated, connected and ready ----------
  let lastWatch = null;
  function renderSeatPanel(m) {
    if (!SEAT_MODE) return;
    $("seatPanel").classList.remove("hidden");
    const conn = (p) => !p.connected ? '<span class="no">未連線</span>'
      : `<span class="ok">${p.client === "web" ? "網頁已連上" : "機器人已連上"}</span>`;
    $("seatList").innerHTML = ["A", "B"].map((s) => {
      const p = m.scoreboard[s];
      if (!p.seated) return `<div class="srow"><span>座位 ${s}：空位</span></div>`;
      const ready = p.ready ? '<span class="ok">已準備</span>' : '<span class="no">未準備</span>';
      return `<div class="srow"><span>座位 ${s}：${esc(p.name)}${s === ME ? "（你）" : ""}</span><span>${conn(p)}・${ready}</span></div>`;
    }).join("");
    const mine = ME ? m.scoreboard[ME] : null;
    const btn = $("readyBtn");
    btn.classList.toggle("hidden", m.started || m.finished || !mine);
    if (mine) { btn.textContent = mine.ready ? "取消準備" : "準備"; btn.classList.toggle("on", mine.ready); }
    const link = $("modeLink");
    link.href = PLAY_MODE ? "/table" : "/table?play=1";
    link.textContent = PLAY_MODE ? "改成交給機器人" : "改成自己打";
    if (!seatNote) $("seatMsg").textContent = m.finished ? "比賽結束了" : m.started ? (m.waiting_reason || "比賽進行中")
      : (m.start_blocker || "雙方都準備好了，馬上開始");
  }
  let seatNote = "", noteTimer = null;
  function note(text) {
    seatNote = text; $("seatMsg").textContent = text;
    clearTimeout(noteTimer); noteTimer = setTimeout(() => { seatNote = ""; if (lastWatch) renderSeatPanel(lastWatch); }, 4000);
  }
  $("readyBtn").onclick = async () => {
    const mine = lastWatch && ME ? lastWatch.scoreboard[ME] : null;
    try {
      const r = await fetch("/api/seat/ready", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session: sessionStorage.getItem("arena_session"), ready: !(mine && mine.ready) }) });
      const j = await r.json();
      if (!j.ok) note(j.error);
    } catch (e) { note("連不到伺服器"); }
  };

  // ---------- playing from the browser: the same protocol a bot uses ----------
  let pws = null, pending = null, actTimer = null, amount = null, presetList = [];
  function connectPlay(session) {
    pws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/match/ws`);
    pws.onopen = () => pws.send(JSON.stringify({ type: "hello", session }));
    pws.onmessage = (e) => {
      const m = JSON.parse(e.data);
      if (m.type === "action_request") { pending = m; renderAct(); }
      else if (m.type === "state" || m.type === "hand_end" || m.type === "hand_start") {
        if (pending && (m.type !== "state" || m.state.to_act !== m.your_seat)) { pending = null; renderAct(); }
      } else if (m.type === "timeout") { pending = null; renderAct(); note(`超時，自動${m.auto_action === "check" ? "過牌" : "棄牌"}`); }
      else if (m.type === "error") note(m.message);
      else if (m.type === "info" || m.type === "waiting") note(m.message);
    };
    pws.onclose = (e) => {
      pending = null; renderAct();
      if (e.code === 4000) return note("另一個連線（例如你的機器人）接手了這個座位");
      if ([4003, 4004, 4011].includes(e.code)) return note(e.code === 4011 ? "管理員清空了你的座位" : "請回帳號頁重新登入入座");
      setTimeout(() => connectPlay(session), 3000);   // network hiccup or a new match: reconnect
    };
  }
  function computePresets(st, lg) {
    const bb = st.bb, cur = Math.max(...st.players.map((p) => p.committed)), list = [];
    if (st.street === "preflop") {
      if (cur <= bb) [2.5, 3, 4].forEach((x) => list.push({ label: `${x}BB`, to: x * bb }));
      else [2.5, 3, 4].forEach((x) => list.push({ label: `${x}x`, to: Math.round(cur * x) }));
    } else {
      [[0.33, "33%"], [0.5, "50%"], [0.75, "75%"], [1, "底池"]].forEach(([f, label]) =>
        list.push({ label, to: Math.round(cur + f * (st.pot + lg.to_call)) }));
    }
    const out = [], seen = new Set();
    for (const p of list) {
      const to = Math.max(lg.min_raise_to, Math.min(lg.max_raise_to, Math.round(p.to / 10) * 10));
      if (!seen.has(to) && to < lg.max_raise_to) { seen.add(to); out.push({ ...p, to }); }
    }
    out.push({ label: "全下", to: lg.max_raise_to });
    return out;
  }
  function setAmount(chips) {
    const lg = pending.state.legal;
    amount = Math.max(lg.min_raise_to, Math.min(lg.max_raise_to, Math.round(chips)));
    $("aAmt").value = Math.round(amount / pending.state.bb * 10) / 10;
    document.querySelectorAll("#presets button").forEach((b, i) => b.classList.toggle("sel", presetList[i] && presetList[i].to === amount));
    $("aRaise").textContent = amount >= lg.max_raise_to ? "全下" : lg.is_bet ? `下注 ${fmt(amount)}` : `加注到 ${fmt(amount)}`;
  }
  function renderAct() {
    clearInterval(actTimer);
    const bar = $("actbar");
    if (!pending) { bar.classList.add("hidden"); return; }
    bar.classList.remove("hidden");
    const st = pending.state, lg = st.legal;
    BB = st.bb;
    $("aFold").disabled = !lg.can_fold;
    $("aCall").textContent = lg.can_check ? "過牌" : `跟注 ${fmt(lg.to_call)}`;
    for (const id of ["aRaise", "presets"]) $(id).classList.toggle("hidden", !lg.can_raise);
    $("aAmt").parentElement.classList.toggle("hidden", !lg.can_raise);
    if (lg.can_raise) {
      presetList = computePresets(st, lg);
      $("presets").innerHTML = presetList.map((p, i) => `<button data-i="${i}">${p.label}</button>`).join("");
      setAmount(presetList[0].to);
    }
    const start = Date.now(), total = pending.time_left;
    const tick = () => {
      const v = Math.max(total - (Date.now() - start) / 1000, 0);
      $("aClock").textContent = v.toFixed(1) + "s";
      $("aClock").classList.toggle("low", v < 5);
    };
    tick(); actTimer = setInterval(tick, 100);
  }
  function act(action) {
    if (!pending || !pws) return;
    const msg = { type: "action", seq: pending.seq, action };
    if (action === "raise") msg.amount = amount;
    pws.send(JSON.stringify(msg));
    pending = null; renderAct();
  }
  $("aFold").onclick = () => act("fold");
  $("aCall").onclick = () => act(pending && pending.state.legal.can_check ? "check" : "call");
  $("aRaise").onclick = () => act("raise");
  $("presets").onclick = (e) => { const b = e.target.closest("button"); if (b && pending) setAmount(presetList[+b.dataset.i].to); };
  $("aAmt").onchange = (e) => { if (pending) setAmount(parseFloat(e.target.value) * pending.state.bb); };
  document.addEventListener("keydown", (e) => {
    if (!pending || e.target.tagName === "INPUT") return;
    const k = e.key.toLowerCase();
    if (k === "f" && pending.state.legal.can_fold) act("fold");
    else if (k === "c") $("aCall").click();
    else if (k === "r" && pending.state.legal.can_raise) act("raise");
  });

  // ---------- rendering ----------
  let shownHand = -1, boardShown = 0, clockTimer = null;

  function renderScore(m) {
    BB = m.config.bb;
    $("handNo").textContent = m.config.hands ? `${m.hand_no}/${m.config.hands}` : m.hand_no;
    for (const s of ["A", "B"]) {
      const p = m.scoreboard[s];
      $(`lbl${s}`).textContent = `${p.name}${p.connected ? "" : "（離線）"}${s === ME ? "（你）" : ""}`;
      $(`br${s}`).textContent = fmt(p.bankroll) + "BB";
      const n = $(`net${s}`);
      n.textContent = `${signed(Math.round(p.net / BB * 10) / 10)}BB · ${signed(p.bb_per_100)} bb/100`;
      n.className = "sub " + (p.net > 0 ? "pos" : p.net < 0 ? "neg" : "");
    }
    $("name0").textContent = m.scoreboard[bottom()].name;
    $("name1").textContent = m.scoreboard[top()].name;
  }

  function renderBanner(m) {
    const b = $("banner");
    if (m.finished) {
      const A = m.scoreboard.A, B = m.scoreboard.B;
      const lead = A.net === B.net ? "平手" : `${A.net > B.net ? A.name : B.name} 獲勝`;
      $("bannerBig").textContent = "MATCH OVER";
      $("bannerSub").innerHTML = `${esc(lead)}<br>${esc(m.end_reason)}<br>${esc(A.name)} ${signed(fmt(A.net))}BB ／ ${esc(B.name)} ${signed(fmt(B.net))}BB`;
      b.classList.remove("hidden");
    } else if (m.waiting_reason) {
      $("bannerBig").textContent = "WAITING";
      $("bannerSub").textContent = m.waiting_reason;
      b.classList.remove("hidden");
    } else if (!m.table) {
      $("bannerBig").textContent = "WAITING";
      $("bannerSub").textContent = m.started ? "等待重新連線" : (m.start_blocker || "即將開始");
      b.classList.remove("hidden");
    } else b.classList.add("hidden");
  }

  function show(m) {
    renderScore(m);
    renderBanner(m);
    renderRecent(m.recent);
    if (!m.table) return;
    const t = m.table, h = t.state;
    // engine seat -> display position (A bottom = 0, B top = 1)
    const pos = t.seats.map((s) => (s === bottom() ? 0 : 1));
    const seatAt = [pos.indexOf(0), pos.indexOf(1)];

    if (shownHand !== t.hand_no) { shownHand = t.hand_no; boardShown = 0; }
    const n = h.board.length;
    if (n !== boardShown || n === 0) {
      $("board").innerHTML = Array.from({ length: 5 }, (_, k) =>
        k < n ? cardHtml(h.board[k], k >= boardShown ? "flip" : "") : slot()).join("");
      boardShown = n;
    }

    const sd = h.finished && h.result.type === "showdown";
    for (const d of [0, 1]) {
      const seat = seatAt[d], p = h.players[seat];
      $(`dealer${d}`).classList.toggle("on", h.button === seat);
      const el = $(`seat${d}`);
      el.classList.toggle("active", h.to_act === seat);
      el.classList.toggle("folded", p.folded);
      el.classList.toggle("winner", h.finished && h.result.winners.length === 1 && h.result.winners[0] === seat);
      const holeKey = JSON.stringify(p.hole) + t.hand_no;
      const hole = $(`hole${d}`);
      if (hole.dataset.k !== holeKey) {
        hole.dataset.k = holeKey;
        hole.innerHTML = p.hole ? p.hole.map((c) => cardHtml(c, "flip")).join("") : cardHtml(null) + cardHtml(null);
      }
      const tag = $(`tag${d}`);
      if (sd) { tag.textContent = h.result.hands[seat]; tag.className = "handtag on" + (h.result.winners.length === 1 && h.result.winners[0] === seat ? " win" : ""); }
      else tag.className = "handtag";
      $(`stack${d}`).textContent = fmt(p.stack) + "BB" + (p.all_in && !h.finished ? " 全下" : "");
      $(`bet${d}`).innerHTML = p.committed > 0 && !h.finished ? `<span class="chip">${chipSvg}</span>${fmt(p.committed)}` : "";
    }
    renderBubbles(h, seatAt);
    renderClock(t, h, seatAt);
    $("pot").innerHTML = `<small>底池</small>${fmt(h.pot)}BB`;
    renderResult(h, t, m);
    renderLog(h, t, m);
  }

  function renderBubbles(h, seatAt) {
    const last = {};
    h.log.forEach((e) => { if (e.action !== "deal" && e.action !== "post") last[e.seat] = e; });
    const cur = h.log.length ? h.log[h.log.length - 1] : null;
    for (const d of [0, 1]) {
      const e = last[seatAt[d]], el = $(`bub${d}`);
      if (!e) { el.className = "bubble"; continue; }
      const allIn = e.all_in && e.action !== "fold" && e.action !== "check";
      el.innerHTML = `<span>${allIn ? "全下" : ACT_ZH[e.action]}</span>` + (e.amount ? `<span class="amt">${fmt(e.amount)}</span>` : "");
      el.className = `bubble on a-${allIn ? "allin" : e.action}${cur && cur.action === "deal" && !h.finished ? " old" : ""}`;
    }
  }

  function renderClock(t, h, seatAt) {
    clearInterval(clockTimer);
    for (const d of [0, 1]) $(`clock${d}`).className = "clock";
    if (h.finished || h.to_act === null) return;
    const d = seatAt.indexOf(h.to_act), el = $(`clock${d}`);
    let left = t.time_left[h.to_act];
    const start = Date.now();
    const tick = () => {
      const v = t.clock_running ? Math.max(left - (Date.now() - start) / 1000, 0) : left;
      el.textContent = v.toFixed(1) + "s";
      el.className = "clock on" + (v < 5 ? " low" : "");
    };
    tick();
    if (t.clock_running) clockTimer = setInterval(tick, 100);
  }

  function renderResult(h, t, m) {
    const el = $("result");
    if (!h.finished) { el.className = "result hidden"; return; }
    const r = h.result, names = t.seats.map((s) => m.scoreboard[s].name);
    let big;
    if (r.winners.length === 2) big = "平分底池";
    else big = `${esc(names[r.winners[0]])} 贏 ${fmt(r.net[r.winners[0]])}BB`;
    const sub = r.type === "showdown"
      ? t.seats.map((s, i) => `${esc(names[i])}：${r.hands[i]}`).join("　")
      : `${esc(names[1 - r.winners[0]])} 棄牌`;
    el.innerHTML = `<div class="big">${big}</div><div class="sub">${sub}</div>`;
    el.className = "result win";
  }

  function renderLog(h, t, m) {
    const names = t.seats.map((s) => m.scoreboard[s].name);
    const cls = t.seats.map((s) => (s === bottom() ? "who-0" : "who-1"));
    const rows = h.log.map((e) => {
      if (e.action === "deal") {
        const cards = e.street === "flop" ? e.cards : e.cards.slice(-1);
        return `<li class="street-row"><span class="st">${STREET_ZH[e.street]}</span>${cards.map(miniCard).join("")}</li>`;
      }
      const ai = e.all_in ? "（全下）" : "";
      const txt = { post: `${e.label} ${fmt(e.amount)}`, fold: "棄牌", check: "過牌", call: `跟注 ${fmt(e.amount)}${ai}`,
        bet: `下注 ${fmt(e.amount)}${ai}`, raise: `加注到 ${fmt(e.amount)}${ai}` }[e.action];
      return `<li><span class="st"></span><span class="${cls[e.seat]}">${esc(names[e.seat])}</span> ${txt}</li>`;
    });
    const el = $("log");
    el.innerHTML = rows.join("");
    el.scrollTop = el.scrollHeight;
  }

  function renderRecent(list) {
    $("recent").innerHTML = (list || []).slice().reverse().map((r) => {
      const res = r.result;
      const iA = r.seats.indexOf(bottom());
      const a = res.net[iA];
      const cards = r.hole.map((hc, i) => hc ? `<span class="who">${esc(r.names[i])} ${hc.map(miniCard).join("")}</span>` : "").filter(Boolean).join(" ");
      const how = res.type === "showdown" ? "攤牌" : "棄牌";
      return `<li><span class="no">#${r.hand_no}</span><span class="${a > 0 ? "pos" : a < 0 ? "neg" : ""}">${esc(r.names[iA])} ${signed(fmt(a))}BB</span>` +
        `<span class="tl">${how}</span>${cards}</li>`;
    }).join("");
  }

  connect();
})();
