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
  document.querySelectorAll(".speed button").forEach((b) => b.onclick = () => {
    stepMs = +b.dataset.ms;
    document.querySelectorAll(".speed button").forEach((x) => x.classList.toggle("sel", x === b));
    if (stepMs === 0 && latest) { queue.length = 0; clearTimeout(timer); timer = null; show(latest); }
  });

  // ---------- socket ----------
  function connect() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    const ws = new WebSocket(`${proto}://${location.host}/match/watch`);
    ws.onmessage = (e) => { const m = JSON.parse(e.data); if (m.type === "watch") enqueue(m); };
    ws.onclose = () => $("offline").classList.remove("hidden");
  }

  // ---------- rendering ----------
  let shownHand = -1, boardShown = 0, clockTimer = null;

  function renderScore(m) {
    BB = m.config.bb;
    $("handNo").textContent = m.config.hands ? `${m.hand_no}/${m.config.hands}` : m.hand_no;
    for (const s of ["A", "B"]) {
      const p = m.scoreboard[s];
      $(`lbl${s}`).textContent = `${p.name}${p.connected ? "" : "（離線）"}`;
      $(`br${s}`).textContent = fmt(p.bankroll) + "BB";
      const n = $(`net${s}`);
      n.textContent = `${signed(Math.round(p.net / BB * 10) / 10)}BB · ${signed(p.bb_per_100)} bb/100`;
      n.className = "sub " + (p.net > 0 ? "pos" : p.net < 0 ? "neg" : "");
    }
    $("name0").textContent = m.scoreboard.A.name;
    $("name1").textContent = m.scoreboard.B.name;
  }

  function renderBanner(m) {
    const b = $("banner");
    if (m.finished) {
      const A = m.scoreboard.A, B = m.scoreboard.B;
      const lead = A.net === B.net ? "平手" : `${A.net > B.net ? A.name : B.name} 獲勝`;
      $("bannerBig").textContent = "MATCH OVER";
      $("bannerSub").innerHTML = `${lead}<br>${m.end_reason}<br>${A.name} ${signed(fmt(A.net))}BB ／ ${B.name} ${signed(fmt(B.net))}BB`;
      b.classList.remove("hidden");
    } else if (!m.table) {
      $("bannerBig").textContent = "WAITING";
      $("bannerSub").textContent = m.started ? "等待重新連線" : "等待雙方機器人連線";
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
    const pos = t.seats.map((s) => (s === "A" ? 0 : 1));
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
    else big = `${names[r.winners[0]]} 贏 ${fmt(r.net[r.winners[0]])}BB`;
    const sub = r.type === "showdown"
      ? t.seats.map((s, i) => `${names[i]}：${r.hands[i]}`).join("　")
      : `${names[1 - r.winners[0]]} 棄牌`;
    el.innerHTML = `<div class="big">${big}</div><div class="sub">${sub}</div>`;
    el.className = "result win";
  }

  function renderLog(h, t, m) {
    const names = t.seats.map((s) => m.scoreboard[s].name);
    const cls = t.seats.map((s) => (s === "A" ? "who-0" : "who-1"));
    const rows = h.log.map((e) => {
      if (e.action === "deal") {
        const cards = e.street === "flop" ? e.cards : e.cards.slice(-1);
        return `<li class="street-row"><span class="st">${STREET_ZH[e.street]}</span>${cards.map(miniCard).join("")}</li>`;
      }
      const ai = e.all_in ? "（全下）" : "";
      const txt = { post: `${e.label} ${fmt(e.amount)}`, fold: "棄牌", check: "過牌", call: `跟注 ${fmt(e.amount)}${ai}`,
        bet: `下注 ${fmt(e.amount)}${ai}`, raise: `加注到 ${fmt(e.amount)}${ai}` }[e.action];
      return `<li><span class="st"></span><span class="${cls[e.seat]}">${names[e.seat]}</span> ${txt}</li>`;
    });
    const el = $("log");
    el.innerHTML = rows.join("");
    el.scrollTop = el.scrollHeight;
  }

  function renderRecent(list) {
    $("recent").innerHTML = (list || []).slice().reverse().map((r) => {
      const res = r.result;
      const iA = r.seats.indexOf("A");
      const a = res.net[iA];
      const cards = r.hole.map((hc, i) => hc ? `<span class="who">${r.names[i]} ${hc.map(miniCard).join("")}</span>` : "").filter(Boolean).join(" ");
      const how = res.type === "showdown" ? "攤牌" : "棄牌";
      return `<li><span class="no">#${r.hand_no}</span><span class="${a > 0 ? "pos" : a < 0 ? "neg" : ""}">${r.names[iA]} ${signed(fmt(a))}BB</span>` +
        `<span class="tl">${how}</span>${cards}</li>`;
    }).join("");
  }

  connect();
})();
