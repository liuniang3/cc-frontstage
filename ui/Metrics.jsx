import React, { useMemo, useState, useEffect, useRef, useId } from "react";
const fields = ["input", "output", "cacheRead", "cacheWrite"];
const good = (n) => Number.isFinite(n) && n >= 0;
const usd = n => `$${+n.toFixed(6)}`;
const fmt = (n) => (good(n) ? new Intl.NumberFormat("zh-CN").format(n) : "—");
const short = (n) =>
  !good(n)
    ? "—"
    : n >= 1e6
      ? `${+(n / 1e6).toFixed(2)}M`
      : n >= 1000
        ? `${+(n / 1000).toFixed(1)}k`
        : fmt(n);
const percent = (a, b) =>
  good(a) && b > 0
    ? a > 0 && (100 * a) / b < 0.1
      ? "<0.1%"
      : `${+((100 * a) / b).toFixed(1)}%`
    : "—";
export function sessionMetrics(messages, selection, savedSelection, contextChannel, nativeId) {
  const assistants = messages.filter(x => x.role === "assistant");
  const rows = assistants.filter(x => !x.meta?.slash || x.meta?.input != null || x.meta?.output != null || x.meta?.costLedger?.checkpoint),
    meta = rows.map(x => x.meta || {});
  const latest = meta.at(-1) || {};
  const sums = {};
  const tail = i => i >= 0 ? [meta[i], ...meta.slice(i + 1)] : meta;
  for (const field of fields) {
    // Result/modelUsage and cost-state are cumulative across CLI resumes.
    const i = meta.findLastIndex(m => good(m.reportedTotals?.[field]));
    const values = tail(i).map((m, n) => i >= 0 && n === 0
      ? m.reportedTotals[field] + (m.unsettledUsage?.[field] || 0) : m[field])
      .concat(meta.slice(0, Math.max(i, 0)).filter(m => m.unreportedTerminal).map(m => m.unsettledUsage?.[field])).filter(good);
    if (values.length) sums[field] = values.reduce((a, b) => a + b, 0);
  }
  const {cost, estimateOnly, incomplete, unassigned} = sessionCost(rows, nativeId);
  const channel = m => m.source === "terminal" ? "terminal" : "print";
  const contextRows = assistants.filter(x => x.meta?.contextModel && good(x.meta.contextUsed) &&
    (!contextChannel || channel(x.meta) === contextChannel));
  const last = contextRows.at(-1), lm = last?.meta;
  let ctx = lm && (!selection || channel(lm) === "terminal" || selection === (lm.modelSelection || savedSelection)) ? lm : null;
  if (ctx && !ctx.contextWindow) {
    // A resumed print turn has not returned its verified result yet, but starts
    // with the chat's existing native ID. A brand-new session has no such cap.
    const session = ctx.nativeSession || (last.state === "running" ? nativeId : null);
    const cap = session && contextRows.findLast(({meta: m}) => m.contextWindow && m.contextModel === ctx.contextModel
      && m.metricRoute === ctx.metricRoute && m.nativeSession === session && channel(m) === channel(ctx));
    if (cap) ctx = { ...ctx, contextWindow: cap.meta.contextWindow, contextSource: "previous" };
  }
  if (ctx && last.state === "running" && good(ctx.contextOutput)) {
    ctx = { ...ctx, contextUsed: ctx.contextUsed + ctx.contextOutput };
  }
  const base = good(sums.input) ? sums.input + (sums.cacheRead || 0) + (sums.cacheWrite || 0) : null,
    ms = latest.liveMs || latest.durationMs;
  const steps =
    meta.length && meta.every((m) => good(m.steps))
      ? meta.reduce((s, m) => s + m.steps, 0)
      : null;
  return {
    turns: messages.filter((x) => x.role === "user").length,
    steps,
    speed: good(latest.output) && ms > 0 ? (latest.output * 1000) / ms : null,
    cost, estimateOnly, incomplete, unassigned,
    hit: percent(sums.cacheRead, base),
    total: good(base) && good(sums.output) ? base + sums.output : null,
    ctx,
    sums,
  };
}

function sessionCost(rows, nativeId) {
  const sessions = new Map();
  for (const row of rows) {
    const key = row.meta?.nativeSession || nativeId || "local";
    if (!sessions.has(key)) sessions.set(key, []);
    sessions.get(key).push(row);
  }
  let cost = 0, unassigned = 0, found = false, estimated = false, reported = false, incomplete = false;
  for (const session of sessions.values()) {
    const checkpoints = new Map();
    let lastLegacy = -1, firstNativeAt = Infinity;
    session.forEach(({meta: m = {}, created}, i) => {
      if (m.costLedger?.checkpoint) {
        const c = m.costLedger.checkpoint;
        if ((checkpoints.get(c.epoch)?.at ?? -1) < c.at) checkpoints.set(c.epoch, c);
        firstNativeAt = Math.min(firstNativeAt, c.at);
      } else if (!m.costLedger && good(m.reportedTotals?.costUsd)) {
        lastLegacy = i;
        checkpoints.set("legacy", {total: m.reportedTotals.costUsd, at: (created || 0) * 1000});
      }
    });
    let native = 0;
    for (const {total, base} of [...checkpoints.values()].sort((a,b) => a.at - b.at)) {
      if (good(base) && total >= base) cost += Math.max(0, base - native) + total - base;
      else cost += Math.max(0, total - native);
      // In a known restore, a new executable can resume from an older native
      // checkpoint. Keep the previous reported spend; count only new work.
      native = good(base) ? total : Math.max(native, total);
      found = reported = true;
    }
    session.forEach(({meta: m = {}, created}, i) => {
      const b = m.costLedger;
      const legacyPending = m.unreportedTerminal || (i >= lastLegacy && (created || 0) * 1000 >= firstNativeAt) ||
        (i >= lastLegacy && firstNativeAt === Infinity);
      const pending = b ? b.pending : legacyPending ? m.estimatedCostUsd : null;
      if (good(pending)) { cost += pending; found = estimated = true; }
      incomplete ||= b ? b.incomplete || !!m.reportedCostIncomplete && !b.checkpoint : legacyPending && (m.estimateIncomplete || m.reportedCostIncomplete);
      if (good(b?.unassigned)) unassigned += b.unassigned;
    });
  }
  return {cost: found ? cost : null, estimateOnly: !reported || estimated, incomplete, unassigned};
}
function ContextRing({ pct }) {
  return <svg viewBox="0 0 20 20" aria-hidden="true"><circle cx="10" cy="10" r="7.5" className="ringTrack"/>{pct !== null && <circle cx="10" cy="10" r="7.5" className="ringValue" pathLength="100" strokeDasharray={`${Math.min(pct,100)} 100`} transform="rotate(-90 10 10)"/>}</svg>;
}

// This receipt follows the reply, whereas the bar below the composer always
// represents the whole session. The CLI's cost checkpoint is cumulative.
export function ReplyUsage({ value }) {
  const m = value?.replyMeter || value;
  const bill = value?.costLedger;
  if (!m || (!bill && ![m.input, m.output, m.replyCostUsd, m.replyEstimatedCostUsd, m.estimatedCostUsd].some(good)) ||
      (bill && ![m.input, m.output, bill.exact, bill.pending, bill.allocatedEstimate].some(good))) return null;
  const ms = m.liveMs || m.durationMs;
  const speed = good(m.output) && ms > 0 ? +(1000 * m.output / ms).toFixed(1) : null;
  const input = good(m.input) ? m.input + (m.cacheRead || 0) + (m.cacheWrite || 0) : null;
  const reported = bill ? bill.exact : m.replyCostUsd;
  const pending = bill ? bill.pending : !m.reportedTotals || good(reported) ? m.estimatedCostUsd : null;
  const portions = bill && [reported, pending, bill.allocatedEstimate].filter(good);
  const cost = bill ? portions.length ? portions.reduce((a,b) => a+b, 0) : null :
    good(reported) ? reported + (good(pending) ? pending : 0) : m.replyEstimatedCostUsd ?? pending;
  const approximate = !good(reported) || good(pending) || (bill ? good(bill.allocatedEstimate) || bill.incomplete : m.estimateIncomplete);
  const partial = approximate && (bill ? bill.incomplete : good(reported) ? m.estimateIncomplete : m.replyEstimateIncomplete || m.estimateIncomplete);
  const basis = !good(cost) ? "CLI 没有报告这条回复的可用费用"
    : approximate ? `${partial ? "按已知用量部分估算" : "含按模型费率估算的费用"}：计入可读取的主回复、子代理和工具用量，未能归属的 CLI 费用看会话用量，不是实扣`
    : "这条回复的 CLI 账单差额，含 CLI 已记账的子代理、工具与辅助调用，不是实扣";
  return <div className="replyUsage" role="group" aria-label="此回复用量">
    <span>{speed ?? "—"} tok/s</span>
    <span title={basis}>API {good(cost) ? `${approximate ? "≈" : ""}${usd(cost)}` : "—"}</span>
    <span>缓存命中 {percent(m.cacheRead, input)}</span>
  </div>;
}

export function Metrics({ detail, selection, selectedLabel, resolvedModel, contextChannel, canRead, readContext }) {
  const [panel, setPanel] = useState(""), [hover, setHover] = useState(false);
  const [reading, setReading] = useState(false), [sample, setSample] = useState(null), [error, setError] = useState("");
  const root = useRef(null), tooltip = useId();
  const m = useMemo(() => sessionMetrics(detail.messages, selection, detail.model, contextChannel, detail.nativeId),
    [detail.messages, selection, detail.model, contextChannel, detail.nativeId]);
  const previous = m.ctx, last = detail.messages.at(-1);
  const same = !resolvedModel || !previous?.contextModel || resolvedModel === previous.contextModel || resolvedModel === previous.cliModel;
  const prior = same ? previous : null;
  const snapshot = sample?.native === detail.nativeId ? sample?.value : null;
  const ctx = snapshot && sample.message === last?.id && last.state !== "running" ? snapshot
    : prior && !prior.contextWindow && snapshot?.contextModel === prior.contextModel && prior.metricRoute === detail.lastRoute
      ? { ...prior, contextWindow: snapshot.contextWindow, contextSource: "previous" } : prior;
  const used = ctx?.contextUsed, cap = ctx?.contextWindow;
  const cost = good(m.cost) ? `$${+m.cost.toFixed(6)}` : "—";
  const priced = m.estimateOnly || m.incomplete;
  const pct = good(used) && cap > 0 ? 100 * used / cap : null;
  const text = pct === null ? good(used) ? `${short(used)} ctx` : "—" : percent(used, cap), contextOpen = panel === "context" || (!panel && hover);
  useEffect(() => {
    const close = e => { if (!root.current?.contains(e.target) || e.key === "Escape") {setPanel(""); setHover(false);} };
    document.addEventListener("pointerdown", close); document.addEventListener("focusin", close); document.addEventListener("keydown", close);
    return () => {document.removeEventListener("pointerdown", close); document.removeEventListener("focusin", close); document.removeEventListener("keydown", close);};
  }, []);
  async function refresh() {
    setReading(true); setError("");
    try { setSample({ value: await readContext(), message: last?.id, native: detail.nativeId }); }
    catch (e) { setError(e.message); } finally { setReading(false); }
  }
  return <section className="inkMeter" aria-label="会话用量" ref={root}>
    <button className="contextBadge" type="button" aria-label={`上下文占用 ${text}`} aria-describedby={contextOpen ? tooltip : undefined} aria-expanded={contextOpen}
      onPointerEnter={e => {if(e.pointerType !== "touch") setHover(true);}} onPointerLeave={() => setHover(false)} onFocus={() => setHover(true)} onBlur={() => setHover(false)}
      onClick={() => {setHover(false); setPanel(panel === "context" ? "" : "context");}}>
      <ContextRing pct={pct}/>{text}
    </button>
    <button type="button" className="meterSummary" aria-label="用量明细" aria-expanded={panel === "usage"} onClick={() => {setHover(false);setPanel(panel === "usage" ? "" : "usage");}}>
      <span>{good(m.speed) ? +m.speed.toFixed(1) : "—"} tok/s</span><span className="meterCost">API {priced && good(m.cost) ? "≈" : ""}{cost}</span><span className="meterHit">缓存命中 {m.hit}</span><span aria-hidden="true">⋯</span>
    </button>
    {contextOpen && <div id={tooltip} role={panel === "context" ? "group" : "tooltip"} aria-label="上下文详情" className="meterPopover">
      <strong>上下文 · {text}</strong><div>{ctx?.contextModel || selectedLabel}</div>
      <div>已用 {fmt(used)} tokens · 上限 {cap > 0 ? fmt(cap) + " tokens" : "CLI 未报告"}</div>
      <small>{!cap ? "CLI 尚未提供此模型的会话上限。" : ctx?.contextSource === "previous" ? "窗口沿用当前连接下同模型的原生报告。" : "来自 Claude Code 的当前或最近原生记录。"}</small>
      {panel === "context" && <><button type="button" disabled={reading || !canRead} onClick={refresh}>{reading ? "读取中…" : "从原生会话读取"}</button><small>只读，不发送消息；CLI 可能向当前供应商请求 token 计数。</small>{error && <div role="status">{error}</div>}</>}
    </div>}
    {panel === "usage" && <div className="meterPopover" aria-label="用量明细面板"><strong>会话用量 · CLI 计量</strong>
      <div>{m.turns} 轮 · {fmt(m.steps)} 步 · 共 {fmt(m.total)} tokens</div><div>输入 {fmt(m.sums.input)} · 输出 {fmt(m.sums.output)}</div>
      <div>缓存读取 {fmt(m.sums.cacheRead)} · 写入 {fmt(m.sums.cacheWrite)} · 缓存命中 {m.hit}</div>
      <div>API {priced && good(m.cost) ? "≈" : ""}{cost}（{m.incomplete ? "已知用量的部分估算" : m.estimateOnly ? "含用量估算" : "CLI 报告"}，不是实扣）</div>
      {m.unassigned > 0 && <div title="这笔费用已计入总额，但 CLI 没有报告它属于哪条回复。">其中 {usd(m.unassigned)} 为未分配的 CLI 费用（可能含后台任务、工具或辅助调用）</div>}
      <small>包含 CLI 已记账的全部用量；未结算时按能读取的主回复、子代理和工具用量估算。速度按最新一轮输出计。</small></div>}
  </section>;
}
