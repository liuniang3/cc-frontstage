import { CodexReport, ManagementLog } from "../CodexPanel.jsx";
/**
 * DeepSeek Harness Web session display adapter (MIT): conversation view tabs,
 * ChatView flow/width, TurnNavigator ladder/preview and sticky Trajectory turns.
 * The only data source is CC Frontstage's projection of Claude Code stream-json.
 */
import React, { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { ReplyMarkdown, replyActions } from "./ReplyMarkdown.jsx";
import { Archive, ArrowDown, ChevronDown, ChevronUp, Copy, FileText, FolderOpen, GitFork, Link2, Paperclip, Scan, X } from "lucide-react";
import { refParts, uriFor } from "../references.jsx";
import { MessageImages, OutputPreview } from "../ImagePreview.jsx";
import { Activity } from "../Activity.jsx";
import { ReplyUsage } from "../Metrics.jsx";
import { QuestionHistory } from "../NativeQuestions.jsx";
import { FileAction } from "./FileAction.jsx";
import { accessName } from "../permissions.js";
import shell from "./ConversationRoot.module.css";
import chatCss from "./ChatView.module.css";
import rail from "./TurnNavigator.module.css";
import panel from "./PanelDetails.module.css";
import turnHeader from "./TrajectoryTurnHeader.module.css";
import turnGroup from "./TrajectoryGroupHeader.module.css";

const cx = (...args) => args.filter(Boolean).join(" ");
const labelDate = stamp => stamp ? new Date(stamp).toLocaleString("zh-CN", { hour12: false }) : "—";
const integer = n => Number.isInteger(n) ? n.toLocaleString("zh-CN") : "—";
const duration = n => Number.isInteger(n) ? `${(n / 1000).toFixed(1)} 秒` : "—";
const stateLabel = { running: "进行中", done: "完成", error: "失败", stopped: "已停止" };
const TURN_PITCH = 24;
export function SessionTabs({ view, setView }) {
  const tabs = [["chat", "对话"], ["trajectory", "轨迹"]];
  return <div className={cx(shell.tabs, "dshViewTabs") }><div className={shell.viewTabs} role="tablist" aria-label="会话视图">
    {tabs.map(([id, label], i) => <button id={`session-tab-${id}`} key={id} type="button" role="tab" aria-controls="session-view" aria-selected={view === id} tabIndex={view === id ? 0 : -1}
      className={cx(shell.tab, view === id && shell.tabActive)} onClick={() => setView(id)} onKeyDown={e => {
        const next = e.key === "Home" ? tabs[0][0] : e.key === "End" ? tabs.at(-1)[0] : ["ArrowLeft", "ArrowRight"].includes(e.key) ? tabs[1-i][0] : null;
        if (next) { e.preventDefault(); setView(next); document.getElementById(`session-tab-${next}`)?.focus(); }
      }}>{label}</button>)}
  </div></div>;
}
function splitTurns(messages) {
  const turns = [];
  for (const row of messages) {
    if (row.role === "user" || !turns.length) turns.push({ id: row.id, user: row.role === "user" ? row : null, rows: [] });
    const t = turns.at(-1); t.rows.push(row);
    if (row.role !== "user") t.answer = row;
  }
  return turns;
}
function TurnNavigator({ turns, selected, go }) {
  const [preview, setPreview] = useState(null);
  const scroller = useRef(null);
  const [edges, setEdges] = useState(0);
  const selectedIndex = Math.max(0, turns.findIndex(t => t.id === selected));
  function updateEdges() {
    const box = scroller.current;
    if (box) setEdges((box.scrollTop > 1 ? 1 : 0) | (box.scrollHeight - box.clientHeight - box.scrollTop > 1 ? 2 : 0));
  }
  function reveal(index) {
    const box = scroller.current;
    if (!box?.clientHeight) return;
    const y = index * TURN_PITCH, inset = TURN_PITCH;
    if (y < box.scrollTop + inset || y + TURN_PITCH > box.scrollTop + box.clientHeight - inset) {
      box.scrollTop = y - (box.clientHeight - TURN_PITCH) / 2;
    }
    updateEdges();
  }
  useLayoutEffect(() => {
    reveal(selectedIndex);
    const observer = new ResizeObserver(() => reveal(selectedIndex));
    observer.observe(scroller.current);
    return () => observer.disconnect();
  }, [selectedIndex, turns.length]);
  function railKey(e, i) {
    const page = Math.max(1, Math.floor(scroller.current.clientHeight / TURN_PITCH) - 1);
    const next = {ArrowUp: i - 1, ArrowDown: i + 1, PageUp: i - page, PageDown: i + page, Home: 0, End: turns.length - 1}[e.key];
    if (next === undefined) return;
    e.preventDefault();
    const index = Math.max(0, Math.min(turns.length - 1, next));
    scroller.current.firstElementChild.children[index]?.focus({ preventScroll: true });
  }
  return <nav className={cx(rail.slot, "dshTurnSlot")} aria-label="回合导航"><div className={cx(rail.frame, "dshTurnRail")}>
    <div ref={scroller} className={rail.scroller} onScroll={updateEdges}
      data-more-before={Boolean(edges & 1)} data-more-after={Boolean(edges & 2)}><div className={rail.marks} style={{ height: turns.length * TURN_PITCH }}>
      {turns.map((turn, i) => <button key={turn.id} type="button" className={cx(rail.mark, turn.id === selected && rail.markActive, turn.answer?.state === "running" && rail.markBusy, preview?.id === turn.id && rail.markPreview)}
        style={{ top: i * TURN_PITCH }} aria-current={turn.id === selected ? "location" : undefined} aria-label={`第 ${i+1} 轮：${(turn.user?.text || "回复").slice(0, 72)}`}
        onKeyDown={e => railKey(e, i)} onFocus={() => { reveal(i); setPreview(turn); }} onBlur={() => setPreview(null)} onPointerEnter={() => setPreview(turn)} onPointerLeave={() => setPreview(null)}
        onClick={() => { setPreview(null); go(turn.id); }}/>)}</div></div>
    {Boolean(edges & 1) && <span className={rail.moreBefore} aria-hidden="true"/>}
    {Boolean(edges & 2) && <span className={rail.moreAfter} aria-hidden="true"/>}
    {preview && <div className={rail.preview} style={{ "--turn-preview-center": "50%" }} aria-hidden="true">
      <div className={rail.previewPrompt}>{preview.user?.text}</div><div className={rail.previewResponse}>{preview.answer?.text}</div>
    </div>}
  </div></nav>;
}
export function Transcript({ detail, receipts, anchor, jump, onLocated, notify, view, setView, titles, onCopyRef, onOpenRef, onFork, allowFork, Mark, onOutput, onOutputMenu }) {
  const turns = useMemo(() => splitTurns(detail.messages), [detail.messages]);
  const [selection, setSelection] = useState(null), [follow, setFollow] = useState(true);
  const elements = useRef(new Map()), stream = useRef(null), tail = useRef(true);
  const go = (id, highlight = false) => {
    const target = elements.current.get(id), viewport = stream.current;
    if (!target || !viewport) return;
    setSelection(id);
    target.focus({ preventScroll: true });
    // Scroll the transcript only (not the page or settings dialog).
    viewport.scrollTop += target.getBoundingClientRect().top - viewport.getBoundingClientRect().top - (target.offsetHeight < viewport.clientHeight && highlight ? Math.max(12, (viewport.clientHeight - target.offsetHeight) / 2) : 12);
    tail.current = viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop < 64;
    setFollow(tail.current);
  };
  const location = jump || anchor;
  useLayoutEffect(() => {
    if (view !== "chat" || !location?.mid) return;
    const f = requestAnimationFrame(() => { go(location.mid, true); onLocated?.(); });
    return () => cancelAnimationFrame(f);
  }, [location?.mid, location?.epoch, view]);
  useLayoutEffect(() => {
    if (view === "chat" && !location?.mid && tail.current && stream.current) stream.current.scrollTop = stream.current.scrollHeight;
  }, [detail.messages, receipts, view]);
  function scroll() {
    const box = stream.current;
    if (!box) return;
    const near = box.scrollHeight - box.clientHeight - box.scrollTop < 64;
    tail.current = near; setFollow(near);
    if (near) { setSelection(turns.at(-1)?.id); return; }
    const line = box.getBoundingClientRect().top + 26;
    let lo = 0, hi = turns.length;
    while (lo < hi) {
      const mid = (lo + hi) >>> 1;
      if ((elements.current.get(turns[mid].id)?.getBoundingClientRect().top ?? Infinity) <= line) lo = mid + 1;
      else hi = mid;
    }
    setSelection(turns[Math.max(0, lo - 1)]?.id);
  }
  const copy = async (text, name) => { try { await navigator.clipboard.writeText(text); notify(`${name}已复制`); } catch { notify("浏览器未允许复制，请选中文字复制。"); } };
  const goToChat = (mid) => { onLocated?.(mid); setView("chat"); };
  if (view === "trajectory") return <Trajectory turns={turns} open={goToChat} allowFork={allowFork} onFork={mid => onFork(detail, mid)} />;
  return <section id="session-view" role="tabpanel" aria-labelledby="session-tab-chat" className={cx(chatCss.frame, "dshTranscript")}>
    <div className={cx(chatCss.root, "thread")}>
      <div className={cx(chatCss.scroll, "stream")} ref={stream} onScroll={scroll}>
        <div className={cx(chatCss.column, "messagegroup")}>
          {detail.pendingFork && <p className="dshSessionNotice"><GitFork size={15}/> 分叉待续聊。发送第一条新消息时，Claude Code 才从原生回合创建独立上下文。</p>}
          {detail.fork_source && <button className="dshForkBack" type="button" onClick={() => onOpenRef({ cid: detail.fork_source })}><GitFork size={14}/> 打开来源会话</button>}
          {detail.messages.map(m => {
            const text = m.text || "", user = m.role === "user", focused = anchor?.mid === m.id;
            const report = user && m.meta?.codexReport;
            const reportAt = report ? text.lastIndexOf(report) : -1;
            const userText = reportAt < 0 ? text : (text.slice(0, reportAt) + text.slice(reportAt + report.length)).trimEnd();
            const reportOnly = !!report && !userText.trim();
            const links = replyActions({ detail, titles, onOpenRef, onOutput, onOutputMenu }, m);
            const { outputs, refButton, outputButton } = links;
            return <article className={cx("msg", user ? "fromUser" : "fromClaude", focused && "refTarget")} key={m.id}
              data-message-id={m.id} data-reply-for={m.meta?.replyTo} data-image-gallery tabIndex={-1} ref={el => { if (el) elements.current.set(m.id, el); else elements.current.delete(m.id); }}>
              <div className="msgAuthor">{user ? <span className="person">{reportOnly ? "C" : "你"}</span> : <Mark small />}<b>{user ? (reportOnly ? "Codex" : "你") : (m.meta?.slash || m.meta?.skill) ? `Claude Code · /${m.meta.slash || m.meta.skill}` : "Claude"}</b>
                {!user && <span className="microlabel">{m.meta?.access && m.meta.access !== "read" ? accessName(m.meta.access) : "CLAUDE CODE"}</span>}
                {user && m.state === "queued" && <span className="microlabel">已送至 CLI · 排队中</span>}
                {user && m.meta?.mergedInto && <span className="microlabel">已合并到下一轮</span>}
                {focused && <span className="targetTag"><Link2 size={12}/> 已定位</span>}
                <time title={labelDate(m.created)}>{labelDate(m.created)}</time>
              </div>
              {!!m.meta?.tools?.length && <details className="dshProcess"><summary>CLI 工具 · {m.meta.tools.length} 次</summary><ul>{m.meta.tools.map((name, i) => <li key={i}>{name}</li>)}</ul></details>}
              {user ? <>{!reportOnly && <div className="userbody">{refParts(userText).map((part, i) => part.uri ? refButton(part, null, i) : part.text)}</div>}{report && <CodexReport body={report}/>}</> :
                <ReplyMarkdown text={text} streaming={m.state === "running"} links={links} />}
              {!!outputs.length && <div className="dshOutputFiles" aria-label="生成文件">{outputs.map(file => <div className="previewOutputCard" key={file.id}>
                {outputButton(file)}<OutputPreview chat={detail.id} mid={m.id} file={file}/>
              </div>)}</div>}
              {user && <MessageImages chat={detail.id} images={m.meta?.images}/> }
              {!!m.files?.length && <div className="inlinefiles">{m.files.filter(n => !m.meta?.images?.some(image => image.name === n)).map((n, i) => <span key={i}><Paperclip size={12}/>{n}</span>)}</div>}
              {!user && m.state === "running" && <span className="typing"><span />{text ? "正在生成" : "正在等待 CLI 回复"}</span>}
              {!user && <Activity chat={detail.id} value={m.meta?.activity} running={m.state === "running"} awaitingApproval={m.meta?.awaitingApproval} />}
              {!user && <QuestionHistory activity={m.meta?.activity} imported={m.meta?.questionHistory}/>}
              {!user && <ReplyUsage value={m.meta} />}
              {m.note && <div className={cx("notebox", m.state === "error" && "warn")}>{m.note.split("\n").map((line, i) => <div key={i}>{line}</div>)}</div>}
              {!!m.meta?.sendAdditions?.length && <details className="sendReceipt"><summary>发送回执 · 查看附加给 CLI 的内容</summary>
                {m.meta.sendAdditions.map((entry, i) => <pre key={i}>{entry}</pre>)}
              </details>}
              {!!m.quotes?.length && <small className="quoteReceipt">发送时附上了 {m.quotes.length} 段引用原文</small>}
              {!!text.trim() && m.state !== "running" && <div className="msgActions">
                <button type="button" className="copy" onClick={() => copy(text, user ? "消息" : "回答")}><Copy size={13} /> {user ? "复制消息" : "复制回答"}</button>
                <button type="button" className="copy" onClick={() => onCopyRef(uriFor(detail.id, m.id))}><Link2 size={13}/> 复制消息链接</button>
                {allowFork && !!m.canFork && <button type="button" className="copy" onClick={() => onFork(detail, m.id)}><GitFork size={13}/> 从此回合分叉</button>}
                {!user && Number.isInteger(m.meta?.durationMs) && <small className="dshTurnStats">{duration(m.meta.durationMs)} · 输入 {integer(m.meta.input)} · 输出 {integer(m.meta.output)}</small>}
              </div>}
            </article>;
          })}
          <ManagementLog rows={receipts}/>
          {!turns.length && !receipts?.length && <p className="loading">这个会话还没有消息。</p>}
        </div>
      </div>
    </div>
    {!!turns.length && <TurnNavigator turns={turns} selected={selection || turns.at(-1)?.id} go={go} />}
    {!follow && <button type="button" className="dshJumpBottom" aria-label="回到最新消息" title="回到最新消息" onClick={() => { tail.current = true; stream.current.scrollTop = stream.current.scrollHeight; setFollow(true); }}><ArrowDown size={17}/></button>}
  </section>;
}
function Trajectory({ turns, open, allowFork, onFork }) {
  const [query, setQuery] = useState(""), [filter, setFilter] = useState("all"), [opened, setOpened] = useState({});
  const needle = query.trim().toLowerCase();
  const displayed = turns.map((t, i) => ({ ...t, i })).filter(t => (!needle || t.rows.some(m => m.text?.toLowerCase().includes(needle) || m.meta?.tools?.some(v => v.toLowerCase().includes(needle)))) &&
    (filter === "all" || (filter === "tools" ? t.answer?.meta?.tools?.length : ["error", "stopped"].includes(t.answer?.state))));
  return <section id="session-view" role="tabpanel" aria-labelledby="session-tab-trajectory" className="dshTrajectory">
    <div role="toolbar" aria-label="轨迹工具栏" className="dshTrajectoryToolbar">
      <input type="search" value={query} onChange={e => setQuery(e.target.value)} aria-label="搜索轨迹" placeholder="搜索轨迹"/>
      <select aria-label="轨迹筛选" value={filter} onChange={e => setFilter(e.target.value)}><option value="all">所有回合</option><option value="tools">有工具调用</option><option value="issues">失败或已停止</option></select>
      <button className="copy" type="button" onClick={() => setOpened(Object.fromEntries(displayed.map(t => [t.id, true])))}><ChevronDown size={13}/> 全部展开</button>
      <button className="copy" type="button" onClick={() => setOpened({})}><ChevronUp size={13}/> 全部折叠</button>
    </div>
    <div className={turnHeader.root}><div className={turnHeader.inner}><span className={turnHeader.title}>回合</span><span className="dshTrajectoryMetrics">输入 · 输出 · 耗时</span></div></div>
    {displayed.map(t => {
      const m = t.answer, tools = m?.meta?.tools || [];
      return <div className="dshTraceTurn" key={t.id}>
        <button type="button" className="dshTraceHead" aria-expanded={!!opened[t.id]} onClick={() => setOpened(prev => ({ ...prev, [t.id]: !prev[t.id] }))}>
          <ChevronDown size={15}/><b>第 {t.i+1} 轮</b><span className="dshTraceExcerpt">{t.user?.text || "Claude"}</span>
          <small>{stateLabel[m?.state] || "—"}</small><span className="dshTrajectoryMetrics">{integer(m?.meta?.input)} · {integer(m?.meta?.output)} · {duration(m?.meta?.durationMs)}</span>
        </button>
        {opened[t.id] && <div className="dshTraceBody">
          {t.rows.map(row => <React.Fragment key={row.id}><div className={turnGroup.root}><b className={turnGroup.title}>{row.role === "user" ? "用户消息" : (row.meta?.slash || row.meta?.skill) ? `Claude Code · /${row.meta.slash || row.meta.skill}` : "Claude 回复"}</b><time className={turnGroup.description}>{labelDate(row.created)}</time><button type="button" className="copy" onClick={() => open(row.id)}>定位到对话</button></div><p>{row.text || row.note || "—"}</p></React.Fragment>)}
          {!!tools.length && <p><b>原生工具：</b>{tools.join("、")}</p>}
          {m?.meta?.model && <p><b>模型：</b>{m.meta.model}</p>}
          {Number.isInteger(m?.meta?.cacheRead) && <p><b>缓存读取 / 写入：</b>{integer(m.meta.cacheRead)} / {integer(m.meta.cacheWrite)}</p>}
          {allowFork && !!m?.canFork && <button className="copy" type="button" onClick={() => onFork(m.id)}><GitFork size={14}/> 从此回合分叉</button>}
        </div>}
      </div>;
    })}
    {!displayed.length && <p className="loading">没有符合筛选的回合。</p>}
  </section>;
}
export function SessionDetails({ codex, terminal, detail, width, tab, setTab, full, setFull, close, copy, show, archive, go, onOutput, onOutputMenu, copyResume }) {
  const rows = detail.messages.filter(m => m.role === "assistant");
  const files = detail.messages.flatMap(m => [
    ...(m.files || []).filter(name => !m.meta?.images?.some(image => image.name === name)).map((name, i) => ({ name, key: m.id+":"+i, mid: m.id })),
    ...(m.meta?.images?.length ? [{ images: m.meta.images, key: m.id+":images", mid: m.id }] : []),
    ...(m.meta?.outputs || []).map(file => ({ file, key: m.id+":"+file.id, mid: m.id })),
  ]);
  const measure = field => rows.some(r => Number.isInteger(r.meta?.[field])) ? rows.reduce((v, r) => v + (r.meta?.[field] || 0), 0) : null;
  return <aside className={cx("dshDetails", tab==="terminal" && "dshTerminalPanel", full && "dshDetailsFull")} style={width ? { "--details-width": `${width}px` } : undefined} aria-label="会话详情面板">
    <div className="dshDetailsHead"><b>会话详情</b><button type="button" className="icon" aria-pressed={full} aria-label={full ? "退出全屏详情" : "全屏查看详情"} onClick={() => setFull(!full)}><Scan size={17}/></button><button type="button" className="icon" aria-label="关闭会话详情" onClick={close}><X size={17}/></button></div>
    <div className="dshDetailsTabs" role="tablist" aria-label="详情视图">{[["details", "详情"], ["files", "附件"], ["terminal", "原生终端"],["codex", "Codex"]].map(([id, text]) => <button type="button" key={id} role="tab" aria-selected={tab === id} onClick={() => setTab(id)}>{text}</button>)}</div>
    {tab === "codex" ? codex : tab === "terminal" ? terminal : tab === "details" ? <div className={panel.details} data-session-panel-details="">
      <b className={panel.title}>{detail.title}</b><div className={panel.line}>创建：{labelDate(detail.created)}</div><div className={panel.line}>更新：{labelDate(detail.updated)}</div>
      <div className={panel.line}>项目：{detail.workspace?.name || "普通对话"}</div>{detail.workspace && <div className={panel.line}>{detail.workspace.path}</div>}
      <div className={panel.status}>{detail.archived ? "已归档 · 只读" : detail.activePhase === "generating" ? "正在生成" : detail.activePhase === "background" ? "后台任务运行中" : detail.pendingFork ? "分叉待续聊" : "可继续"}</div>
      <div className={panel.facts}><span className={panel.fact}>{rows.length} 轮</span><span className={panel.fact}>输入 {integer(measure("input"))}</span><span className={panel.fact}>输出 {integer(measure("output"))}</span><span className={panel.fact}>耗时 {duration(measure("durationMs"))}</span></div>
      {detail.nativeId && <div className={panel.line}>
        Claude Code 原生会话 ID：<code>{detail.nativeId}</code>
        <div className="desc">若 /resume 列表不显示，可在 PowerShell 中按 ID 续聊。请先停止CC Frontstage内的同一会话。</div>
        <button type="button" className="copy" onClick={() => copyResume(detail.resumeCommand)}>复制终端续聊命令</button>
      </div>}
      <div className="dshDetailsActions"><button className="copy" type="button" onClick={copy}><Link2 size={14}/> 复制会话链接</button>
        {detail.project && <button type="button" className="copy" onClick={() => show(detail.project)}><FolderOpen size={14}/> 在资源管理器中打开</button>}
        {detail.archived && <button type="button" className="copy" onClick={archive}><Archive size={14}/> 恢复会话</button>}</div>
    </div> : <ul className="dshDetailFiles">{files.map(f => <li key={f.key} data-image-gallery>{f.images ? <MessageImages chat={detail.id} images={f.images}/> : f.file ? <>
      <FileAction file={f.file} open={() => onOutput(detail.id, f.mid, f.file, "open")}
        context={e => onOutputMenu(e, detail.id, f.mid, f.file)} />
      <OutputPreview chat={detail.id} mid={f.mid} file={f.file}/></> : <button type="button" className="copy" onClick={() => go(f.mid)}><FileText size={15}/>{f.name}</button>}</li>)}{!files.length && <li className="desc">本会话没有附件。</li>}</ul>}
  </aside>;
}
