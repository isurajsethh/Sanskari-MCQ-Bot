import base64
import hashlib
import json
from typing import Any, Dict, List, Optional


def _xor_obfuscate(plain_bytes: bytes, key_str: str) -> str:
    key_b = key_str.encode("utf-8")
    out = bytes(b ^ key_b[i % len(key_b)] for i, b in enumerate(plain_bytes))
    return base64.b64encode(out).decode("ascii")


def build_quiz_html(
    questions: List[Dict[str, Any]],
    title: str = "Mr. Sanskari Quiz Test",
    duration_seconds: int = 900,
    password: Optional[str] = None,
) -> str:
    clean_qs: List[Dict[str, Any]] = []
    for row in questions:
        q_str = str(row.get("question", "")).strip()
        opts = [str(o).strip() for o in (row.get("options") or [])[:4]]
        while len(opts) < 4:
            opts.append(f"Option {len(opts) + 1}")
        c_idx = int(row.get("correct_index", 0))
        if not (0 <= c_idx < 4):
            c_idx = 0
        expl = str(row.get("explanation", "")).strip()
        if q_str:
            clean_qs.append(
                {
                    "q": q_str,
                    "opts": opts[:4],
                    "ans": c_idx,
                    "exp": expl,
                }
            )

    payload_json = json.dumps(clean_qs, ensure_ascii=False).encode("utf-8")
    pw_clean = (password or "").strip()
    has_pw = bool(pw_clean)
    pw_hash = hashlib.sha256(pw_clean.encode("utf-8")).hexdigest() if has_pw else ""
    encoded_q = _xor_obfuscate(payload_json, pw_clean) if has_pw else base64.b64encode(payload_json).decode("ascii")
    dur_sec = max(30, int(duration_seconds or 900))
    safe_title = json.dumps(title, ensure_ascii=False)

    return f"""<!DOCTYPE html>
<html lang="hi">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>{title} — Mr. Sanskari</title>
<style>
  :root {{
    --bg: #090b10;
    --card: #121622;
    --card2: #181e2f;
    --text: #f3f6ff;
    --muted: #9aa6c7;
    --accent: #a855f7;
    --accent2: #22c55e;
    --danger: #ef4444;
    --gold: #facc15;
    --border: rgba(255,255,255,0.12);
  }}
  * {{ box-sizing: border-box; font-family: system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif; }}
  body {{
    margin: 0;
    background: radial-gradient(circle at top, #18102b 0%, var(--bg) 55%);
    color: var(--text);
    min-height: 100vh;
    padding: 16px;
  }}
  .container {{ max-width: 860px; margin: 0 auto; }}
  .panel {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 20px;
    box-shadow: 0 12px 32px rgba(0,0,0,0.45);
  }}
  .brand-badge {{
    display: inline-block;
    padding: 5px 12px;
    border-radius: 999px;
    background: rgba(168,85,247,0.18);
    border: 1px solid rgba(168,85,247,0.45);
    color: #e9d5ff;
    font-weight: 700;
    font-size: 13px;
    letter-spacing: 0.4px;
  }}
  .title {{ margin: 12px 0 6px; font-size: 24px; }}
  .subtitle {{ color: var(--muted); font-size: 14px; margin-bottom: 18px; }}
  .mode-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; margin-bottom: 18px; }}
  .mode-btn {{
    text-align: left;
    background: var(--card2);
    border: 1px solid var(--border);
    color: var(--text);
    padding: 14px;
    border-radius: 12px;
    cursor: pointer;
    transition: 0.15s;
  }}
  .mode-btn.active {{ border-color: var(--accent); background: rgba(168,85,247,0.18); }}
  .primary-btn {{
    width: 100%;
    padding: 14px 18px;
    border: none;
    border-radius: 12px;
    background: linear-gradient(135deg, #9333ea, #6366f1);
    color: #fff;
    font-size: 16px;
    font-weight: 700;
    cursor: pointer;
  }}
  .topbar {{
    position: sticky;
    top: 10px;
    z-index: 20;
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 10px;
    background: rgba(18,22,34,0.95);
    backdrop-filter: blur(8px);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 10px 14px;
    margin-bottom: 14px;
  }}
  .corner-controls {{ display: flex; align-items: center; gap: 8px; }}
  .timer-pill {{
    background: rgba(250,204,21,0.14);
    border: 1px solid rgba(250,204,21,0.45);
    color: var(--gold);
    padding: 7px 12px;
    border-radius: 10px;
    font-weight: 700;
    font-size: 14px;
  }}
  .submit-pill {{
    background: var(--accent2);
    color: #07130b;
    border: none;
    padding: 8px 14px;
    border-radius: 10px;
    font-weight: 800;
    cursor: pointer;
  }}
  .opts-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 10px; margin: 14px 0; }}
  .opt-btn {{
    text-align: left;
    padding: 12px 14px;
    border-radius: 12px;
    border: 1px solid var(--border);
    background: var(--card2);
    color: var(--text);
    cursor: pointer;
    font-size: 15px;
  }}
  .opt-btn.selected {{ border-color: #60a5fa; background: rgba(59,130,246,0.2); }}
  .opt-btn.correct {{ border-color: var(--accent2); background: rgba(34,197,94,0.22); }}
  .opt-btn.wrong {{ border-color: var(--danger); background: rgba(239,68,68,0.22); }}
  .nav-row {{ display: flex; flex-wrap: wrap; justify-content: space-between; gap: 10px; margin-top: 14px; }}
  .sec-btn {{
    padding: 9px 14px;
    border-radius: 10px;
    border: 1px solid var(--border);
    background: var(--card2);
    color: var(--text);
    cursor: pointer;
  }}
  .palette {{ display: flex; flex-wrap: wrap; gap: 6px; margin-top: 16px; }}
  .pal-dot {{
    width: 34px; height: 34px; border-radius: 8px;
    border: 1px solid var(--border); background: var(--card2); color: var(--text); cursor: pointer; font-weight: 600;
  }}
  .pal-dot.answered {{ background: rgba(168,85,247,0.35); border-color: var(--accent); }}
  .pal-dot.current {{ outline: 2px solid #fff; }}
  .feedback {{ margin-top: 10px; padding: 10px 12px; border-radius: 10px; background: var(--card2); font-size: 14px; }}
  .hidden {{ display: none !important; }}
  input.pw-input {{
    width: 100%; padding: 12px; border-radius: 10px; border: 1px solid var(--border);
    background: var(--card2); color: var(--text); font-size: 16px; margin-bottom: 12px;
  }}
  .review-item {{ border: 1px solid var(--border); border-radius: 12px; padding: 12px; margin-top: 10px; background: var(--card2); }}
</style>
</head>
<body>
<div class="container">
  <div id="pwScreen" class="panel {'hidden' if not has_pw else ''}">
    <span class="brand-badge">👑 Mr. Sanskari Protected Test</span>
    <h2 class="title">पासवर्ड दर्ज करें</h2>
    <p class="subtitle">इस टेस्ट को खोलने के लिए 5 अक्षरों का सही पासवर्ड डालें।</p>
    <input id="pwInput" class="pw-input" type="password" maxlength="16" placeholder="5-letter password..." />
    <button class="primary-btn" onclick="unlockTest()">Unlock Test 🔓</button>
    <p id="pwErr" style="color:#f87171;margin-top:10px;"></p>
  </div>

  <div id="homeScreen" class="panel {'hidden' if has_pw else ''}">
    <span class="brand-badge">👑 Mr. Sanskari • @isurajsethh</span>
    <h1 class="title" id="homeTitle"></h1>
    <p class="subtitle" id="homeMeta"></p>
    <div class="mode-grid">
      <button id="mPractice" class="mode-btn active" onclick="chooseMode('practice')">
        <strong>📘 Mode 1: Practice Mode</strong><br/>
        <span style="color:var(--muted);font-size:13px;">विकल्प चुनते ही सही/ग़लत और व्याख्या तुरंत दिखेगी।</span>
      </button>
      <button id="mExam" class="mode-btn" onclick="chooseMode('exam')">
        <strong>🎯 Mode 2: Exam Mode</strong><br/>
        <span style="color:var(--muted);font-size:13px;">अंत में Submit करने पर पूरा स्कोर और रिज़ल्ट दिखेगा।</span>
      </button>
    </div>
    <button class="primary-btn" onclick="startQuiz()">Start Test 🚀</button>
  </div>

  <div id="quizScreen" class="hidden">
    <div class="topbar">
      <div>
        <strong id="qCounter">Q 1/1</strong> • <span id="liveScore">Score: 0</span>
      </div>
      <div class="corner-controls">
        <div class="timer-pill" id="timerBox">⏳ 00:00</div>
        <button class="submit-pill" onclick="finishQuiz()">Submit</button>
      </div>
    </div>

    <div class="panel">
      <div id="qText" style="font-size:18px;font-weight:700;line-height:1.5;"></div>
      <div id="optsBox" class="opts-grid"></div>
      <div id="feedbackBox" class="feedback hidden"></div>
      <div class="nav-row">
        <button class="sec-btn" onclick="prevQ()">⬅️ Previous</button>
        <button class="sec-btn" onclick="nextQ()">Next ➡️</button>
      </div>
      <div id="paletteBox" class="palette"></div>
    </div>
  </div>

  <div id="resultScreen" class="panel hidden">
    <span class="brand-badge">🏆 Mr. Sanskari Result</span>
    <h2 class="title" id="medalTitle"></h2>
    <p id="resSummary" style="font-size:16px;line-height:1.6;"></p>
    <div class="nav-row" style="justify-content:flex-start;gap:10px;margin:14px 0;">
      <button id="wrongOnlyBtn" class="submit-pill hidden" onclick="retryWrongOnly()">🔁 Wrong Only Practice</button>
      <button class="sec-btn" onclick="location.reload()">🔄 Home / Restart</button>
    </div>
    <div id="reviewList"></div>
  </div>
</div>

<script>
const QUIZ_TITLE = {safe_title};
const HAS_PW = {str(has_pw).lower()};
const PW_HASH = "{pw_hash}";
const ENCODED_PAYLOAD = "{encoded_q}";
const TOTAL_SECONDS = {dur_sec};

let QUESTIONS = [];
let activeSet = [];
let mode = "practice";
let curIdx = 0;
let userAns = {{}};
let remainingSec = TOTAL_SECONDS;
let timerInt = null;

function utf8FromB64(b64) {{
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return new TextDecoder().decode(bytes);
}}

function decodeQuestions(pw) {{
  if (!HAS_PW) {{
    return JSON.parse(utf8FromB64(ENCODED_PAYLOAD));
  }}
  const bin = atob(ENCODED_PAYLOAD);
  const kb = new TextEncoder().encode(pw);
  const dec = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) {{
    dec[i] = bin.charCodeAt(i) ^ kb[i % kb.length];
  }}
  return JSON.parse(new TextDecoder().decode(dec));
}}

async function sha256Hex(str) {{
  const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(str));
  return Array.from(new Uint8Array(buf)).map(b => b.toString(16).padStart(2, "0")).join("");
}}

async function unlockTest() {{
  const val = (document.getElementById("pwInput").value || "").trim();
  const h = await sha256Hex(val);
  if (h !== PW_HASH) {{
    document.getElementById("pwErr").textContent = "❌ ग़लत पासवर्ड! कृपया सही 5-अक्षर पासवर्ड डालें।";
    return;
  }}
  QUESTIONS = decodeQuestions(val);
  document.getElementById("pwScreen").classList.add("hidden");
  document.getElementById("homeScreen").classList.remove("hidden");
  initHome();
}}

function initHome() {{
  if (!HAS_PW && QUESTIONS.length === 0) {{
    QUESTIONS = decodeQuestions("");
  }}
  document.getElementById("homeTitle").textContent = QUIZ_TITLE;
  document.getElementById("homeMeta").textContent = `कुल प्रश्न: ${{QUESTIONS.length}} | समय: ${{Math.floor(TOTAL_SECONDS / 60)}}m ${{TOTAL_SECONDS % 60}}s`;
}}

function chooseMode(m) {{
  mode = m;
  document.getElementById("mPractice").classList.toggle("active", m === "practice");
  document.getElementById("mExam").classList.toggle("active", m === "exam");
}}

function startQuiz(customList = null) {{
  activeSet = customList || QUESTIONS.slice();
  curIdx = 0;
  userAns = {{}};
  remainingSec = TOTAL_SECONDS;
  document.getElementById("homeScreen").classList.add("hidden");
  document.getElementById("resultScreen").classList.add("hidden");
  document.getElementById("quizScreen").classList.remove("hidden");
  renderQuestion();
  startTimer();
}}

function startTimer() {{
  if (timerInt) clearInterval(timerInt);
  updateTimerLabel();
  timerInt = setInterval(() => {{
    remainingSec--;
    updateTimerLabel();
    if (remainingSec <= 0) {{
      clearInterval(timerInt);
      finishQuiz();
    }}
  }}, 1000);
}}

function updateTimerLabel() {{
  const s = Math.max(0, remainingSec);
  const mm = String(Math.floor(s / 60)).padStart(2, "0");
  const ss = String(s % 60).padStart(2, "0");
  document.getElementById("timerBox").textContent = `⏳ ${{mm}}:${{ss}}`;
}}

function currentScore() {{
  let sc = 0;
  activeSet.forEach((q, idx) => {{
    if (userAns[idx] !== undefined && userAns[idx] === q.ans) sc++;
  }});
  return sc;
}}

function renderQuestion() {{
  const q = activeSet[curIdx];
  const labels = ["A", "B", "C", "D"];
  document.getElementById("qCounter").textContent = `Q ${{curIdx + 1}}/${{activeSet.length}}`;
  document.getElementById("liveScore").textContent = mode === "practice" ? `Score: ${{currentScore()}}` : "Exam Mode";
  document.getElementById("qText").textContent = `${{curIdx + 1}}. ${{q.q}}`;

  const optsBox = document.getElementById("optsBox");
  const fb = document.getElementById("feedbackBox");
  fb.classList.add("hidden");
  fb.innerHTML = "";
  optsBox.innerHTML = "";

  const chosen = userAns[curIdx];
  q.opts.forEach((optText, i) => {{
    const btn = document.createElement("button");
    btn.className = "opt-btn";
    btn.textContent = `${{labels[i]}}) ${{optText}}`;
    if (chosen === i) btn.classList.add("selected");
    if (mode === "practice" && chosen !== undefined) {{
      if (i === q.ans) btn.classList.add("correct");
      else if (i === chosen && chosen !== q.ans) btn.classList.add("wrong");
    }}
    btn.onclick = () => {{
      userAns[curIdx] = i;
      renderQuestion();
    }};
    optsBox.appendChild(btn);
  }});

  if (mode === "practice" && chosen !== undefined) {{
    const ok = chosen === q.ans;
    fb.classList.remove("hidden");
    fb.innerHTML = (ok ? "✅ <strong>सही उत्तर!</strong>" : `❌ <strong>ग़लत!</strong> सही उत्तर: <strong>${{labels[q.ans]}}) ${{q.opts[q.ans]}}</strong>`) +
      (q.exp ? `<br/><span style="color:var(--muted)">व्याख्या: ${{q.exp}}</span>` : "");
  }}

  const pal = document.getElementById("paletteBox");
  pal.innerHTML = "";
  activeSet.forEach((_, idx) => {{
    const dot = document.createElement("button");
    dot.className = "pal-dot";
    if (userAns[idx] !== undefined) dot.classList.add("answered");
    if (idx === curIdx) dot.classList.add("current");
    dot.textContent = String(idx + 1);
    dot.onclick = () => {{ curIdx = idx; renderQuestion(); }};
    pal.appendChild(dot);
  }});
}}

function prevQ() {{ if (curIdx > 0) {{ curIdx--; renderQuestion(); }} }}
function nextQ() {{ if (curIdx + 1 < activeSet.length) {{ curIdx++; renderQuestion(); }} }}

function finishQuiz() {{
  if (timerInt) clearInterval(timerInt);
  document.getElementById("quizScreen").classList.add("hidden");
  document.getElementById("resultScreen").classList.remove("hidden");

  const labels = ["A", "B", "C", "D"];
  let correct = 0, wrong = 0, skipped = 0;
  const wrongItems = [];
  const revBox = document.getElementById("reviewList");
  revBox.innerHTML = "";

  activeSet.forEach((q, i) => {{
    const ch = userAns[i];
    let statusTxt = "";
    if (ch === undefined) {{
      skipped++;
      wrongItems.push(q);
      statusTxt = "⚪ छूटा हुआ";
    }} else if (ch === q.ans) {{
      correct++;
      statusTxt = "✅ सही";
    }} else {{
      wrong++;
      wrongItems.push(q);
      statusTxt = "❌ ग़लत";
    }}

    const card = document.createElement("div");
    card.className = "review-item";
    card.innerHTML = `
      <div><strong>Q${{i + 1}}. ${{q.q}}</strong> — <span>${{statusTxt}}</span></div>
      <div style="margin-top:6px;font-size:14px;">आपका उत्तर: <strong>${{ch !== undefined ? `${{labels[ch]}}) ${{q.opts[ch]}}` : "कोई नहीं"}}</strong> | सही उत्तर: <strong>${{labels[q.ans]}}) ${{q.opts[q.ans]}}</strong></div>
      ${{q.exp ? `<div style="margin-top:4px;color:var(--muted);font-size:13px;">व्याख्या: ${{q.exp}}</div>` : ""}}
    `;
    revBox.appendChild(card);
  }});

  const total = activeSet.length;
  const acc = total > 0 ? ((correct / total) * 100).toFixed(1) : "0.0";
  let medal = "🏅 अच्छा प्रयास";
  if (total > 0 && correct === total) medal = "💎 Diamond Medal (100% सही!)";
  else if (Number(acc) >= 85) medal = "🥇 Gold Medal";
  else if (Number(acc) >= 65) medal = "🥈 Silver Medal";
  else if (Number(acc) >= 45) medal = "🥉 Bronze Medal";

  document.getElementById("medalTitle").textContent = medal;
  document.getElementById("resSummary").innerHTML =
    `कुल अंक: <strong>${{correct}} / ${{total}}</strong> • सही: <strong>${{correct}}</strong> • ग़लत: <strong>${{wrong}}</strong> • छूटे: <strong>${{skipped}}</strong> • एक्यूरेसी: <strong>${{acc}}%</strong>`;

  const wBtn = document.getElementById("wrongOnlyBtn");
  if (wrongItems.length > 0) {{
    wBtn.classList.remove("hidden");
    wBtn.textContent = `🔁 Wrong Only Practice (${{wrongItems.length}})`;
    wBtn.onclick = () => startQuiz(wrongItems);
  }} else {{
    wBtn.classList.add("hidden");
  }}
}}

if (!HAS_PW) {{
  initHome();
}}
</script>
</body>
</html>
"""
