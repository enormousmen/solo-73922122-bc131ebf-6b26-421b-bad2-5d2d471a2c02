"use strict";

const POLL_MS = 2000;
let eventOffset = 0;
const EVENT_LIMIT = 20;
let eventTotal = 0;
let pollTimer = null;
let lastServerTime = null;

const $ = (id) => document.getElementById(id);

function fmtTime(ts) {
  if (!ts) return "—";
  const d = new Date(ts * 1000);
  const p = (n, w = 2) => String(n).padStart(w, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}.${p(d.getMilliseconds(), 3)}`;
}

function fmtNum(n, digits = 0) {
  if (n === null || n === undefined) return "—";
  return Number(n).toLocaleString("zh-CN", { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  let body = null;
  try {
    body = await res.json();
  } catch (_e) {
    /* non-JSON */
  }
  if (!res.ok) {
    const msg = (body && body.error) || `${res.status} ${res.statusText}`;
    throw new Error(msg);
  }
  return body;
}

let toastTimer = null;
function toast(message, isError = false) {
  const el = $("toast");
  el.textContent = message;
  el.classList.toggle("error", isError);
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 4200);
}

function setTop(status) {
  const dot = $("live-dot");
  dot.classList.toggle("alert", !!status.state.in_alert);
  dot.classList.toggle("live", !status.state.in_alert);
  lastServerTime = status.server_time;
  const rule = status.active_rule;
  $("topstatus").textContent =
    `v${rule.version} · ${rule.threshold_ms}ms × ${rule.consecutive} · ` +
    (status.state.in_alert ? "告警中" : "正常");
}

function renderStatus(status) {
  setTop(status);
  const rule = status.active_rule;
  const st = status.state;

  $("st-version").textContent = `v${rule.version}`;
  $("st-threshold").textContent = `${fmtNum(rule.threshold_ms, 1)} ms`;
  $("st-consecutive-req").textContent = rule.consecutive;
  $("st-consecutive").textContent = st.consecutive;
  $("server-time").textContent = `服务器时间 ${fmtTime(status.server_time)}`;

  const pillar = $("st-alert");
  pillar.textContent = st.in_alert ? "告警中" : "正常";
  pillar.className = "pill " + (st.in_alert ? "bad" : "ok");

  const pct = Math.min(100, (st.consecutive / Math.max(1, rule.consecutive)) * 100);
  $("breach-progress").style.width = `${pct}%`;
  $("breach-progress-label").textContent =
    `连续超限 ${st.consecutive} / ${rule.consecutive}` +
    (st.open_episode ? ` · 断连 #${st.open_episode.id} 起于 ${fmtTime(st.open_episode.started_ts)}` : "");

  $("st-samples").textContent = fmtNum(status.samples.count);
  $("st-retention").textContent = fmtNum(status.samples.retention);
  $("st-events").textContent = fmtNum(status.events_total);
  $("st-episodes").textContent = fmtNum(status.episodes_total);
  $("st-last-sample").textContent = status.samples.last_id ?? "—";

  if (!status.trial && prefilledVersion !== rule.version) {
    // Prefill the trial form from the live rule so the demo starts from a
    // meaningful baseline, without clobbering values the operator typed.
    $("trial-threshold").value = rule.threshold_ms;
    $("trial-consecutive").value = rule.consecutive;
    prefilledVersion = rule.version;
  }
  renderTrial(status.trial);
}

function renderTrial(trial) {
  const createBtn = $("trial-create");
  const cancelBtn = $("trial-cancel");
  const activateBtn = $("trial-activate");
  const badge = $("trial-badge");

  if (!trial) {
    badge.hidden = true;
    cancelBtn.hidden = true;
    activateBtn.hidden = true;
    createBtn.disabled = false;
    $("trial-empty").hidden = false;
    $("trial-body").hidden = true;
    return;
  }

  badge.hidden = false;
  cancelBtn.hidden = false;
  activateBtn.hidden = false;
  createBtn.disabled = true;
  $("trial-empty").hidden = true;
  $("trial-body").hidden = false;

  const rule = trial.rule;
  $("tr-version").textContent = `v${rule.version}（待启用）`;
  $("tr-samples").textContent = fmtNum(rule.preview.sample_count);
  $("tr-alerts").textContent = fmtNum(rule.preview.alert_count);
  $("tr-recoveries").textContent = fmtNum(rule.preview.recovery_count);
  $("tr-endstate").textContent = trial.state.in_alert
    ? `告警中（连续 ${trial.state.consecutive}）`
    : `正常（连续 ${trial.state.consecutive}）`;
  $("tr-shadow").textContent =
    `${fmtNum(rule.shadow.sample_count)} 条（暂扣告警 ${fmtNum(rule.shadow.alert_count)} / 恢复 ${fmtNum(rule.shadow.recovery_count)}）`;
}

let lastTrialId = null;
let prefilledVersion = null;

async function refreshTrialEvents(trial) {
  if (!trial) {
    lastTrialId = null;
    $("trial-events").querySelector("tbody").innerHTML = "";
    return;
  }
  const id = trial.rule.id;
  if (id !== lastTrialId) {
    lastTrialId = id;
    $("trial-events").querySelector("tbody").innerHTML = "";
  }
  const data = await api(`/api/trials/${id}/events?limit=60`);
  const tbody = $("trial-events").querySelector("tbody");
  const rows = data.withheld_events.items;
  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="5" class="muted">暂无试算事件（尚未达到告警条件）</td></tr>`;
    return;
  }
  tbody.innerHTML = rows
    .map((e) => {
      const cls = e.kind === "alert" ? "kind-preview" : "kind-recovery";
      const label = e.kind === "alert" ? "告警" : "恢复";
      return `<tr><td class="${cls}">${label}</td><td>${e.sample_id}</td>` +
        `<td>${fmtNum(e.duration_ms, 1)}</td><td>${e.consecutive}</td>` +
        `<td>${e.origin === "preview" ? "回放" : e.origin === "shadow" ? "实时暂扣" : "补算"}</td></tr>`;
    })
    .join("");
}

async function refreshStatus() {
  try {
    const status = await api("/api/status");
    renderStatus(status);
    if (status.trial) await refreshTrialEvents(status.trial).catch(() => {});
    else await refreshTrialEvents(null);
  } catch (err) {
    $("topstatus").textContent = `连接失败：${err.message}`;
    $("live-dot").className = "dot";
  }
}

async function refreshEvents() {
  const kind = $("event-kind").value;
  const qs = new URLSearchParams({ limit: EVENT_LIMIT, offset: eventOffset });
  if (kind) qs.set("kind", kind);
  const data = await api(`/api/events?${qs}`);
  eventTotal = data.total;
  const tbody = $("events-table").querySelector("tbody");
  if (!data.items.length) {
    tbody.innerHTML = `<tr><td colspan="9" class="muted">暂无记录</td></tr>`;
  } else {
    tbody.innerHTML = data.items
      .map((e) => {
        const cls = e.kind === "alert" ? "kind-alert" : "kind-recovery";
        const label = e.kind === "alert" ? "告警" : "恢复";
        const cause = e.cause === "activation" ? "换版补记" : "实时";
        return `<tr><td>${e.id}</td><td class="${cls}">${label}</td>` +
          `<td>v${e.rule_version}</td><td>${fmtTime(e.ts)}</td>` +
          `<td>${fmtNum(e.duration_ms, 1)}</td><td>${fmtNum(e.threshold_ms, 1)}</td>` +
          `<td>${e.consecutive}</td><td>${cause}</td><td>${e.episode_id ?? "—"}</td></tr>`;
      })
      .join("");
  }
  const page = Math.floor(eventOffset / EVENT_LIMIT) + 1;
  const pages = Math.max(1, Math.ceil(eventTotal / EVENT_LIMIT));
  $("page-label").textContent = `第 ${page} / ${pages} 页 · 共 ${eventTotal} 条`;
  $("prev-page").disabled = eventOffset <= 0;
  $("next-page").disabled = eventOffset + EVENT_LIMIT >= eventTotal;
}

async function refreshRules() {
  const data = await api("/api/rules?limit=30");
  const tbody = $("rules-table").querySelector("tbody");
  const labels = { active: "生效中", retired: "已退役", trial: "试算中", cancelled: "已取消" };
  tbody.innerHTML = data.items
    .map((r) => {
      const cls = r.status === "active" ? "kind-recovery" : "";
      return `<tr><td class="${cls}">v${r.version}</td><td>${fmtNum(r.threshold_ms, 1)}</td>` +
        `<td>${r.consecutive}</td><td>${labels[r.status] || r.status}</td>` +
        `<td>${fmtTime(r.created_at)}</td></tr>`;
    })
    .join("");
}

async function refreshSamples() {
  const data = await api("/api/samples?limit=15");
  const tbody = $("samples-table").querySelector("tbody");
  tbody.innerHTML = data.items
    .map((s) => `<tr><td>${s.id}</td><td>${fmtNum(s.duration_ms, 1)}</td><td>${fmtTime(s.received_at)}</td></tr>`)
    .join("");
}

async function refreshAll() {
  await refreshStatus();
  await Promise.all([refreshEvents(), refreshRules(), refreshSamples(), refreshDrill()]);
}

function startPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(async () => {
    await refreshStatus();
    await Promise.all([refreshEvents(), refreshRules(), refreshSamples(), refreshDrill()]);
  }, POLL_MS);
}

/* ---------------- three-site drill ---------------- */

const VERDICT_LABEL = { breach: "两地超限", ok: "两地正常", insufficient: "证据不足" };
const ROUND_STATUS_LABEL = { open: "待判", decided: "待生效", applied: "已生效" };
let drillState = null;

async function refreshDrill() {
  try {
    const data = await api("/api/drill");
    drillState = data.drill;
    renderDrill(data);
  } catch (err) {
    /* drill panel stays on its last good state; do not disturb the page */
  }
}

function renderDrill(data) {
  const badge = $("drill-badge");
  const empty = $("drill-empty");
  const body = $("drill-body");
  const d = data.drill;

  if (!d || d.status !== "running") {
    badge.hidden = true;
    empty.hidden = false;
    body.hidden = true;
    const startBtn = $("dk-start");
    if (startBtn) startBtn.hidden = false;
    empty.textContent = d
      ? "上一场演练已结束。点击下方按钮可开始新演练（将重新快照当前生效规则）。"
      : "尚未开始演练。开场将快照当前生效规则的阈值与连续超限次数并整场沿用；演练读数与正式上报完全隔离，不会影响上方的正式告警。";
    if (!d) return;
  }
  badge.hidden = false;
  empty.hidden = true;
  body.hidden = false;
  const startBtn = $("dk-start");
  if (startBtn) startBtn.hidden = true;

  $("dk-threshold").textContent = `${fmtNum(d.threshold_ms, 1)} ms`;
  $("dk-consecutive").textContent = d.consecutive;
  $("dk-clock").textContent = `${d.clock_s} s`;
  $("dk-streak").textContent = `${d.consec_breaches} / ${d.consecutive}`;
  const alertPill = $("dk-alert");
  alertPill.textContent = d.in_alert ? "演练告警中" : "正常";
  alertPill.className = "pill " + (d.in_alert ? "bad" : "ok");

  const pending = data.rounds.filter((r) => r.status !== "applied").length;
  $("dk-pending-hint").textContent =
    `待判/待生效 ${pending} / ${data.max_pending_rounds} 轮` +
    (pending >= data.max_pending_rounds ? "（先推进时钟让轮次定案/生效）" : "");
  $("dk-open-round").disabled = pending >= data.max_pending_rounds;

  renderDrillRounds(data);
  renderDrillEvents(data);
}

function renderDrillRounds(data) {
  const wrap = $("dk-rounds");
  if (!data.rounds.length) {
    wrap.innerHTML = `<div class="empty muted">还没有轮次，点“开一轮”开始。</div>`;
    return;
  }
  wrap.innerHTML = data.rounds
    .map((r) => {
      const statusCls =
        r.status === "open" ? "kind-preview"
        : r.status === "decided" ? "kind-alert"
        : "kind-recovery";
      const verdict = r.verdict
        ? `<span class="dk-verdict ${r.verdict === "insufficient" ? "kind-preview" : r.verdict === "breach" ? "kind-alert" : "kind-recovery"}">${VERDICT_LABEL[r.verdict]}</span>`
        : "";
      const readings = r.readings
        .map((rd) => {
          const cls = rd.breached ? "kind-alert" : "kind-recovery";
          return `<li><span>${rd.site_label}</span>` +
            `<b class="${cls}">${fmtNum(rd.duration_ms, 1)} ms</b>` +
            `<span class="muted">@${rd.at_clock_s}s · ${rd.breached ? "超限" : "正常"}</span></li>`;
        })
        .join("");
      let controls = "";
      if (r.status === "open") {
        const left = Math.max(0, data.window_s - (data.drill.clock_s - r.opened_at_s));
        controls = data.sites
          .filter((s) => r.pending_sites.includes(s.id))
          .map((s) => `
            <div class="dk-report">
              <span class="dk-site">${s.label}</span>
              <input type="number" min="0" step="0.1" value="${rd_default(s.id)}"
                     data-round="${r.round_no}" data-site="${s.id}" class="dk-duration" />
              <button type="button" class="go dk-submit" data-round="${r.round_no}" data-site="${s.id}"
                ${left <= 0 ? "disabled" : ""}>填报${left <= 0 ? "（已到期）" : ""}</button>
            </div>`)
          .join("");
        if (!controls) controls = `<span class="muted">三地均已填报，等待定案或窗口结束。</span>`;
      }
      return `
      <div class="dk-round ${r.status}">
        <div class="dk-round-head">
          <strong>第 ${r.round_no} 轮</strong>
          <span class="${statusCls}">${ROUND_STATUS_LABEL[r.status]}</span>
          ${verdict}
          <span class="muted">开轮 @${r.opened_at_s}s · 窗口至 @${r.expires_at_s}s</span>
        </div>
        <ul class="dk-readings">${readings || `<li class="muted">暂无读数</li>`}</ul>
        <div class="dk-controls">${controls}</div>
      </div>`;
    })
    .join("");
}

function rd_default(site) {
  // Suggested demo values: two quiet sites, one jittery site.
  return { beijing: 120, shanghai: 150, guangzhou: 900 }[site] ?? 120;
}

function renderDrillEvents(data) {
  const tbody = $("dk-events").querySelector("tbody");
  if (!data.events.length) {
    tbody.innerHTML = `<tr><td colspan="5" class="muted">演练尚未产生告警/恢复（单地抖动不触发，需两地连续超限达到连续次数）</td></tr>`;
    return;
  }
  tbody.innerHTML = data.events
    .map((e) => {
      const cls = e.kind === "alert" ? "kind-alert" : "kind-recovery";
      const label = e.kind === "alert" ? "演练告警" : "演练恢复";
      return `<tr><td>${e.round_no}</td><td class="${cls}">${label}</td>` +
        `<td>@${e.at_clock_s}s</td><td>${fmtNum(e.threshold_ms, 1)}</td><td>${e.consecutive}</td></tr>`;
    })
    .join("");
}

$("dk-rounds").addEventListener("click", async (ev) => {
  const btn = ev.target.closest(".dk-submit");
  if (!btn || btn.disabled) return;
  const roundNo = Number(btn.dataset.round);
  const site = btn.dataset.site;
  const input = document.querySelector(
    `.dk-duration[data-round="${roundNo}"][data-site="${site}"]`
  );
  const duration_ms = Number(input.value);
  if (!Number.isFinite(duration_ms) || duration_ms < 0) {
    toast("耗时需为非负数字", true);
    return;
  }
  try {
    const res = await api(`/api/drill/rounds/${roundNo}/readings`, {
      method: "POST",
      body: JSON.stringify({ site, duration_ms }),
    });
    if (res.applied_events.length) {
      const e = res.applied_events[0];
      toast(`第 ${e.round_no} 轮生效：${e.kind === "alert" ? "演练告警" : "演练恢复"}`);
    } else {
      toast(`${site === "beijing" ? "北京" : site === "shanghai" ? "上海" : "广州"}读数已记录`);
    }
    await refreshDrill();
  } catch (err) {
    toast(err.message, true);
    await refreshDrill().catch(() => {});
  }
});

$("dk-open-round").addEventListener("click", async () => {
  try {
    await api("/api/drill/rounds", { method: "POST" });
    toast("已开一轮");
    await refreshDrill();
  } catch (err) {
    toast(err.message, true);
  }
});

$("dk-advance").addEventListener("click", async () => {
  const seconds = Number($("dk-step").value);
  if (!Number.isInteger(seconds) || seconds <= 0) {
    toast("推进秒数需为正整数", true);
    return;
  }
  try {
    const res = await api("/api/drill/clock/advance", {
      method: "POST",
      body: JSON.stringify({ seconds }),
    });
    const expired = res.expired_rounds.length
      ? `；第 ${res.expired_rounds.join("、")} 轮到期定案`
      : "";
    const applied = res.applied_events.length
      ? `；第 ${res.applied_events.map((e) => e.round_no).join("、")} 轮生效（${
          res.applied_events.map((e) => (e.kind === "alert" ? "告警" : "恢复")).join("、")
        }）`
      : "";
    toast(`演练时钟推进到 ${res.clock_s}s${expired}${applied}`);
    await refreshDrill();
  } catch (err) {
    toast(err.message, true);
  }
});

$("dk-end").addEventListener("click", async () => {
  if (!confirm("结束当前演练？轮次与演练记录保留可查，正式告警不受影响。")) return;
  try {
    await api("/api/drill/end", { method: "POST" });
    toast("演练已结束");
    await refreshDrill();
  } catch (err) {
    toast(err.message, true);
  }
});

/* Drill start button lives next to the empty-state message. */
(function addDrillStartButton() {
  const empty = $("drill-empty");
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "primary";
  btn.id = "dk-start";
  btn.textContent = "开始三地演练（快照当前规则）";
  btn.style.marginTop = "10px";
  empty.after(btn);
  btn.addEventListener("click", async () => {
    btn.disabled = true;
    try {
      const res = await api("/api/drill/start", { method: "POST" });
      const d = res.drill;
      toast(`演练开始：沿用 ${d.threshold_ms}ms × ${d.consecutive}`);
      await refreshDrill();
    } catch (err) {
      toast(err.message, true);
    } finally {
      btn.disabled = false;
    }
  });
})();

/* ---------------- actions ---------------- */

$("ingest-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const value = Number($("duration").value);
  try {
    const res = await api("/api/samples", {
      method: "POST",
      body: JSON.stringify({ duration_ms: value }),
    });
    const r = res.results[0];
    if (r.event) {
      toast(r.event.kind === "alert" ? `已触发告警（断连 #${r.event.episode_id}）` : `已恢复（断连 #${r.event.episode_id}）`);
    } else {
      toast(`已上报 ${value}ms（连续超限 ${r.state.consecutive}）`);
    }
    await refreshAll();
  } catch (err) {
    toast(err.message, true);
  }
});

$("seq-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const values = $("seq").value
    .split(",")
    .map((v) => v.trim())
    .filter(Boolean)
    .map(Number);
  if (!values.length || values.some((v) => !Number.isFinite(v) || v < 0)) {
    toast("序列需为逗号分隔的非负数", true);
    return;
  }
  try {
    const res = await api("/api/samples/seq", {
      method: "POST",
      body: JSON.stringify({ values }),
    });
    const issued = res.results.filter((r) => r.event);
    toast(`已上报 ${res.ingested} 条${issued.length ? `，新增 ${issued.length} 条告警/恢复记录` : ""}`);
    await refreshAll();
  } catch (err) {
    toast(err.message, true);
  }
});

$("burst").addEventListener("click", async () => {
  try {
    const res = await api("/api/demo/seed", { method: "POST", body: JSON.stringify({ rounds: 6 }) });
    toast(`演示流量已灌入 ${res.ingested} 条`);
    await refreshAll();
  } catch (err) {
    toast(err.message, true);
  }
});

$("trial-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  try {
    const res = await api("/api/trials", {
      method: "POST",
      body: JSON.stringify({
        threshold_ms: Number($("trial-threshold").value),
        consecutive: Number($("trial-consecutive").value),
      }),
    });
    const p = res.preview;
    toast(
      `v${res.rule.version} 试算完成：回放 ${p.sample_count} 条，预计 ${p.alert_count} 次告警 / ${p.recovery_count} 次恢复，已暂扣`
    );
    await refreshAll();
  } catch (err) {
    toast(err.message, true);
  }
});

$("trial-activate").addEventListener("click", async () => {
  const btn = $("trial-activate");
  btn.disabled = true;
  try {
    const status = await api("/api/status");
    if (!status.trial) return;
    const rule = status.trial.rule;
    if (!confirm(`启用规则 v${rule.version}（${rule.threshold_ms}ms × ${rule.consecutive}）？\n启用后将直接接管最新样本状态，不重扫历史。`)) return;
    const res = await api(`/api/trials/${rule.id}/activate`, { method: "POST" });
    const map = { continued: "沿用原告警", recovered: "补记恢复", alerted: "补记告警", unchanged: "状态不变" };
    toast(`已启用 v${res.activated.version}：${map[res.transition] || res.transition}${res.catch_up_samples ? `，补算 ${res.catch_up_samples} 条` : ""}`);
    await refreshAll();
  } catch (err) {
    toast(`启用失败：${err.message}`, true);
    await refreshAll().catch(() => {});
  } finally {
    btn.disabled = false;
  }
});

$("trial-cancel").addEventListener("click", async () => {
  const btn = $("trial-cancel");
  btn.disabled = true;
  try {
    const status = await api("/api/status");
    if (!status.trial) return;
    if (!confirm(`取消试算 v${status.trial.rule.version}？原规则 v${status.active_rule.version} 继续生效。`)) return;
    const res = await api(`/api/trials/${status.trial.rule.id}/cancel`, { method: "POST" });
    toast(`已取消试算，v${res.active.version} 继续生效`);
    await refreshAll();
  } catch (err) {
    toast(`取消失败：${err.message}`, true);
    await refreshAll().catch(() => {});
  } finally {
    btn.disabled = false;
  }
});

$("events-refresh").addEventListener("click", () => refreshEvents().catch((e) => toast(e.message, true)));
$("event-kind").addEventListener("change", () => { eventOffset = 0; refreshEvents().catch((e) => toast(e.message, true)); });
$("prev-page").addEventListener("click", () => { eventOffset = Math.max(0, eventOffset - EVENT_LIMIT); refreshEvents().catch((e) => toast(e.message, true)); });
$("next-page").addEventListener("click", () => { eventOffset += EVENT_LIMIT; refreshEvents().catch((e) => toast(e.message, true)); });

/* Demo reset: only available when the server exposes it; hides otherwise. */
const resetBtn = $("demo-reset");
resetBtn.addEventListener("click", async () => {
  if (!confirm("清空全部样本、告警记录并恢复默认规则？此操作不可撤销。")) return;
  try {
    await api("/api/demo/reset", { method: "POST" });
    eventOffset = 0;
    toast("演示数据已清空");
    await refreshAll();
  } catch (err) {
    toast(err.message, true);
  }
});

(async function boot() {
  try {
    await refreshAll();
  } catch (err) {
    toast(err.message, true);
  }
  startPolling();
})();
