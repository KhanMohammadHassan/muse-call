"""Self-contained dark-mode tailnet console (`GET /dashboard`) for muse-call.

Zero external CDN dependencies, zero embedded secrets, XSS-safe DOM rendering.
Stores the operator's Bearer token only in browser `sessionStorage`.
"""

from __future__ import annotations


def render_dashboard_html() -> str:
    return """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>muse-call Console</title>
  <style>
    :root {
      --bg: #0b1120;
      --card: #111827;
      --border: #1f2937;
      --text: #f3f4f6;
      --muted: #9ca3af;
      --accent: #38bdf8;
      --ok: #22c55e;
      --warn: #f59e0b;
      --err: #ef4444;
    }
    * { box-sizing: border-box; }
    body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: var(--bg); color: var(--text); line-height: 1.45; }
    header { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; padding: 16px 24px; border-bottom: 1px solid var(--border); background: rgba(17,24,39,0.85); }
    .brand { display: flex; align-items: center; gap: 10px; font-weight: 700; font-size: 18px; }
    .pill { display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 600; background: #1f2937; color: var(--muted); }
    .pill.ok { background: rgba(34,197,94,0.16); color: #86efac; }
    .pill.err { background: rgba(239,68,68,0.18); color: #fca5a5; }
    .pill.warn { background: rgba(245,158,11,0.18); color: #fcd34d; }
    .wrap { max-width: 1120px; margin: 0 auto; padding: 20px 24px 48px; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(155px, 1fr)); gap: 12px; margin-bottom: 20px; }
    .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px; }
    .kpi-label { font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: .04em; }
    .kpi-val { font-size: 28px; font-weight: 700; margin-top: 4px; }
    .row { display: grid; grid-template-columns: 1.2fr 1fr; gap: 16px; margin-bottom: 20px; }
    @media (max-width: 820px) { .row { grid-template-columns: 1fr; } }
    h2 { margin: 0 0 12px; font-size: 15px; color: #e5e7eb; }
    input, textarea, select { width: 100%; background: #0f172a; color: var(--text); border: 1px solid var(--border); border-radius: 8px; padding: 9px 11px; font: inherit; font-size: 13px; }
    textarea { resize: vertical; min-height: 64px; }
    button { background: var(--accent); color: #082f49; border: 0; border-radius: 8px; padding: 8px 14px; font-weight: 600; font-size: 13px; cursor: pointer; }
    button.sec { background: #1f2937; color: var(--text); }
    button.danger { background: var(--err); color: #fff; }
    button.ok { background: var(--ok); color: #052e16; }
    button:disabled { opacity: 0.55; cursor: not-allowed; }
    .toolbar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 12px; }
    .tabs { display: flex; gap: 6px; flex-wrap: wrap; }
    .tabs button.active { background: var(--accent); color: #082f49; }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { text-align: left; padding: 10px 8px; border-bottom: 1px solid var(--border); vertical-align: top; }
    th { font-size: 11px; text-transform: uppercase; letter-spacing: .04em; color: var(--muted); }
    .badge { display: inline-block; padding: 2px 7px; border-radius: 6px; font-size: 11px; font-weight: 700; }
    .b-in { background: rgba(56,189,248,0.18); color: #7dd3fc; }
    .b-out { background: rgba(167,139,250,0.18); color: #c4b5fd; }
    .muted { color: var(--muted); font-size: 12px; }
    .actions { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
    .toast { margin-top: 8px; font-size: 12px; color: var(--muted); min-height: 18px; }
    .hidden { display: none !important; }
    .modal-bg { position: fixed; inset: 0; background: rgba(0,0,0,0.72); display: flex; align-items: center; justify-content: center; padding: 16px; z-index: 50; }
    .modal { width: 100%; max-width: 390px; background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 22px; }
  </style>
</head>
<body>
  <header>
    <div class="brand">
      <span>muse-call</span>
      <span id="sip-pill" class="pill">Checking SIP...</span>
      <span id="ks-pill" class="pill hidden">KILL SWITCH ON</span>
    </div>
    <div class="actions">
      <button id="ks-btn" class="sec" type="button">Toggle Kill Switch</button>
      <button id="refresh-btn" class="sec" type="button">Refresh</button>
      <button id="logout-btn" class="sec" type="button">Set Token</button>
    </div>
  </header>

  <main class="wrap">
    <section class="grid">
      <div class="card"><div class="kpi-label">Calls (24h)</div><div id="kpi-total" class="kpi-val">—</div></div>
      <div class="card"><div class="kpi-label">Answered</div><div id="kpi-ans" class="kpi-val" style="color:var(--ok)">—</div></div>
      <div class="card"><div class="kpi-label">Unanswered</div><div id="kpi-unans" class="kpi-val" style="color:var(--warn)">—</div></div>
      <div class="card"><div class="kpi-label">Failed</div><div id="kpi-fail" class="kpi-val" style="color:var(--err)">—</div></div>
      <div class="card"><div class="kpi-label">Voice / STT</div><div id="kpi-stt" class="kpi-val" style="font-size:15px;margin-top:10px">—</div></div>
    </section>

    <section class="row">
      <div class="card">
        <h2>Test Call Me Now</h2>
        <textarea id="call-msg" placeholder="Type a short message to speak on your phone..."></textarea>
        <div class="actions" style="margin-top:10px">
          <select id="call-urgency" style="width:auto">
            <option value="urgent">urgent (ring)</option>
            <option value="normal">normal</option>
          </select>
          <button id="call-btn" class="ok" type="button">Place Call</button>
        </div>
        <div id="call-toast" class="toast"></div>
      </div>

      <div class="card">
        <h2>Cached Agent Context (<code>/context</code>)</h2>
        <div id="ctx-meta" class="muted" style="margin-bottom:6px">Not loaded</div>
        <div id="ctx-summary" style="font-size:13px;white-space:pre-wrap">No context snapshot pushed yet.</div>
        <div id="patch-status" class="muted" style="margin-top:12px"></div>
      </div>
    </section>

    <section class="card">
      <div class="toolbar">
        <h2 style="margin:0">Recent Calls &amp; Spoken Instructions</h2>
        <div class="tabs">
          <button class="sec active" data-filter="all" type="button">All</button>
          <button class="sec" data-filter="inbound" type="button">Inbound</button>
          <button class="sec" data-filter="outbound" type="button">Outbound</button>
          <button class="sec" data-filter="pending" type="button">Pending Ack</button>
        </div>
      </div>
      <div style="overflow-x:auto">
        <table>
          <thead>
            <tr>
              <th>Time (IST)</th>
              <th>Dir</th>
              <th>Status</th>
              <th>Instruction / Transcript</th>
              <th>Dur / STT</th>
              <th>Action</th>
            </tr>
          </thead>
          <tbody id="calls-body">
            <tr><td colspan="6" class="muted">Enter your Bearer token to load calls.</td></tr>
          </tbody>
        </table>
      </div>
    </section>
  </main>

  <div id="tok-modal" class="modal-bg hidden">
    <div class="modal">
      <h2 style="margin-bottom:6px">Operator Bearer Token</h2>
      <p class="muted" style="margin-top:0">Stored only in this browser tab's <code>sessionStorage</code>.</p>
      <input id="tok-input" type="password" placeholder="Paste API_BEARER_TOKEN">
      <div class="actions" style="margin-top:12px;justify-content:flex-end">
        <button id="tok-save" type="button">Connect</button>
      </div>
    </div>
  </div>

  <script>
    const TOK_KEY = 'muse_call_bearer';
    let currentFilter = 'all';
    let killSwitchActive = false;

    const el = id => document.getElementById(id);
    const getToken = () => sessionStorage.getItem(TOK_KEY) || '';
    const authHeaders = () => ({ 'Authorization': 'Bearer ' + getToken(), 'Content-Type': 'application/json' });

    function showTokenModal(show) {
      el('tok-modal').classList.toggle('hidden', !show);
      if (show) el('tok-input').focus();
    }

    async function loadHealth() {
      const resp = await fetch('/health');
      const h = await resp.json();
      const sip = h.sip || {};
      const pill = el('sip-pill');
      pill.textContent = sip.registered ? ('SIP Online (' + (sip.mode || 'ok') + ')') : 'SIP Offline';
      pill.className = 'pill ' + (sip.registered ? 'ok' : 'err');
      killSwitchActive = !!h.kill_switch_active;
      el('ks-pill').classList.toggle('hidden', !killSwitchActive);
      el('ks-pill').className = 'pill err' + (killSwitchActive ? '' : ' hidden');
      el('ks-btn').textContent = killSwitchActive ? 'Disable Kill Switch' : 'Enable Kill Switch';
      el('ks-btn').className = killSwitchActive ? 'ok' : 'danger';
      const s = h.stats_24h || {};
      el('kpi-total').textContent = s.total ?? 0;
      el('kpi-ans').textContent = s.answered ?? 0;
      el('kpi-unans').textContent = s.unanswered ?? 0;
      el('kpi-fail').textContent = s.failed ?? 0;
      const cfg = h.config || {};
      el('kpi-stt').textContent = (cfg.tts_backend || 'edge') + ' / ' + (cfg.stt_backend || 'local');
      if (h.patches) {
        el('patch-status').textContent = h.patches.ok
          ? ('Binary patches verified (' + (h.patches.checked || 0) + ' files)')
          : ('Patch check: ' + (h.patches.detail || 'missing PATCHES.json'));
      }
    }

    async function loadContext() {
      if (!getToken()) return;
      const resp = await fetch('/context', { headers: authHeaders() });
      if (!resp.ok) return;
      const data = await resp.json();
      if (!data.context) {
        el('ctx-meta').textContent = 'Empty';
        el('ctx-summary').textContent = 'No context snapshot pushed yet.';
        return;
      }
      const c = data.context;
      el('ctx-meta').textContent = (c.expired ? 'Expired · ' : 'Fresh · ') + (c.updated_at || '');
      el('ctx-summary').textContent = c.summary || '(no summary)';
    }

    async function loadCalls() {
      if (!getToken()) { showTokenModal(true); return; }
      const params = new URLSearchParams({ limit: '40' });
      if (currentFilter === 'inbound') params.set('direction', 'inbound');
      if (currentFilter === 'outbound') params.set('direction', 'outbound');
      if (currentFilter === 'pending') { params.set('direction', 'inbound'); params.set('with_transcript', 'true'); params.set('pending', 'true'); }
      const resp = await fetch('/calls?' + params.toString(), { headers: authHeaders() });
      if (resp.status === 401) { showTokenModal(true); return; }
      const data = await resp.json();
      const body = el('calls-body');
      body.replaceChildren();
      if (!data.calls || data.calls.length === 0) {
        const tr = document.createElement('tr');
        const td = document.createElement('td');
        td.colSpan = 6; td.className = 'muted'; td.textContent = 'No matching calls.';
        tr.appendChild(td); body.appendChild(tr); return;
      }
      for (const c of data.calls) {
        const tr = document.createElement('tr');
        const tdTime = document.createElement('td');
        tdTime.className = 'muted';
        tdTime.textContent = (c.timestamp_ist || '').replace('T', ' ').slice(0, 19);
        const tdDir = document.createElement('td');
        const db = document.createElement('span');
        db.className = 'badge ' + (c.direction === 'inbound' ? 'b-in' : 'b-out');
        db.textContent = c.direction === 'inbound' ? 'IN' : 'OUT';
        tdDir.appendChild(db);
        const tdSt = document.createElement('td');
        const sb = document.createElement('span');
        sb.className = 'pill ' + (c.status === 'answered' ? 'ok' : (c.status === 'failed' ? 'err' : 'warn'));
        sb.textContent = c.status;
        tdSt.appendChild(sb);
        const tdTx = document.createElement('td');
        const mainText = document.createElement('div');
        mainText.textContent = c.instruction || c.transcript || c.message_preview || '—';
        tdTx.appendChild(mainText);
        if (c.transcript && c.instruction && c.transcript !== c.instruction) {
          const raw = document.createElement('div');
          raw.className = 'muted'; raw.textContent = 'raw: ' + c.transcript;
          tdTx.appendChild(raw);
        }
        const tdDur = document.createElement('td');
        tdDur.className = 'muted';
        const sttMs = c.stt && c.stt.duration_ms ? (' · stt ' + c.stt.duration_ms + 'ms') : '';
        tdDur.textContent = (c.duration_sec || 0) + 's' + sttMs;
        const tdAct = document.createElement('td');
        if (c.direction === 'inbound' && c.transcript && !c.acked) {
          const btn = document.createElement('button');
          btn.type = 'button'; btn.className = 'sec'; btn.textContent = 'Ack';
          btn.onclick = async () => {
            btn.disabled = true;
            await fetch('/calls/' + encodeURIComponent(c.call_id) + '/ack', {
              method: 'POST', headers: authHeaders(), body: JSON.stringify({ acked_by: 'dashboard' })
            });
            refreshAll();
          };
          tdAct.appendChild(btn);
        } else if (c.acked) {
          const ok = document.createElement('span');
          ok.className = 'muted'; ok.textContent = 'Acked';
          tdAct.appendChild(ok);
        }
        tr.append(tdTime, tdDir, tdSt, tdTx, tdDur, tdAct);
        body.appendChild(tr);
      }
    }

    async function refreshAll() {
      await Promise.allSettled([loadHealth(), loadContext(), loadCalls()]);
    }

    el('tok-save').onclick = () => {
      sessionStorage.setItem(TOK_KEY, el('tok-input').value.trim());
      showTokenModal(false);
      refreshAll();
    };
    el('logout-btn').onclick = () => showTokenModal(true);
    el('refresh-btn').onclick = refreshAll;
    el('ks-btn').onclick = async () => {
      if (!getToken()) { showTokenModal(true); return; }
      await fetch('/kill-switch', {
        method: 'POST',
        headers: authHeaders(),
        body: JSON.stringify({ enabled: !killSwitchActive }),
      });
      refreshAll();
    };
    el('call-btn').onclick = async () => {
      if (!getToken()) { showTokenModal(true); return; }
      const msg = el('call-msg').value.trim();
      if (!msg) return;
      el('call-btn').disabled = true;
      el('call-toast').textContent = 'Calling...';
      try {
        const resp = await fetch('/call', {
          method: 'POST',
          headers: authHeaders(),
          body: JSON.stringify({ message: msg, urgency: el('call-urgency').value, conversation_id: 'dashboard-test' }),
        });
        const d = await resp.json();
        el('call-toast').textContent = resp.ok
          ? ('Done: ' + d.status + (d.transcript ? (' · "' + d.transcript + '"') : ''))
          : ('Error: ' + (d.detail || resp.status));
      } catch (e) {
        el('call-toast').textContent = 'Error: ' + e.message;
      } finally {
        el('call-btn').disabled = false;
        refreshAll();
      }
    };
    document.querySelectorAll('.tabs button').forEach(btn => {
      btn.onclick = () => {
        document.querySelectorAll('.tabs button').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        currentFilter = btn.dataset.filter;
        loadCalls();
      };
    });

    loadHealth();
    if (getToken()) { refreshAll(); } else { showTokenModal(true); }
    setInterval(loadHealth, 15000);
  </script>
</body>
</html>"""
