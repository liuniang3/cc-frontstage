import { CodexPanel, CodexReleaseSetting } from "./CodexPanel.jsx";
import React, { createContext, useContext, useEffect, useLayoutEffect, useRef, useState, useCallback } from "react";
import { createRoot } from "react-dom/client";
import {
  ArrowUpRight,
  ArrowRight,
  Archive,
  GitFork,
  PanelLeft,
  PanelRight,
  SlidersHorizontal,
  BookOpen,
  Check,
  CheckCheck,
  ChevronRight,
  CircleHelp,
  Copy,
  Download,
  Feather,
  FileText,
  FolderOpen,
  FolderPlus,
  Layers,
  Link2,
  Undo2,
  LoaderCircle,
  Menu,
  MoreHorizontal,
  PenLine,
  Plus,
  Power,
  RefreshCw,
  Search,
  Settings2,
  ShieldCheck,
  Waypoints,
  X,
} from "lucide-react";
import {
  sessionUri, parseRef, draftRefs, QuotePreview,
} from "./references.jsx";
import { WorkspaceSidebar, sidebarKey, DEFAULT_VIEW } from "./sidebar.jsx";
import { captureMenu, PopupMenu, sessionMenu, projectMenu, viewMenu } from "./dsh/SessionMenu.jsx";
import { ComposerTools } from "./ComposerTools.jsx";
import { Metrics } from './Metrics.jsx';
import { NativeQuestions } from "./NativeQuestions.jsx";
import { QuotaCard } from './QuotaCard.jsx';
import { NativeTerminal } from './NativeTerminal.jsx';
import { SessionTabs, Transcript, SessionDetails } from "./dsh/Conversation.jsx";
import { accessOptions, accessName } from "./permissions.js";
import { attachmentLimitLabel, clipboardFiles, MAX_TOTAL, readFiles } from "./attachments.js";
import { draftImage, ImagePreviewProvider, ImageThumb } from "./ImagePreview.jsx";
import { useSlashMenu } from "./dsh/SlashMenu.jsx";
import sidebarCss from "./dsh/SidebarRoot.module.css";
import headerCss from "./dsh/HeaderLeadingControls.module.css";
import toolbarCss from "./dsh/WorkspaceBrowser.module.css";
import inputCss from "./dsh/InputBar.module.css";
import heroCss from "./dsh/HeroShell.module.css";
import "./dsh/design-platform.css";
import "./dsh/corner-shape.css";
import "./dsh/scrollbar.css";
import "./style.css";
import "./dsh/adapter.css";
import "./desktop-sidebar.css";
import "./responsive.css";
import "./window-frame.css";
import "./native-questions.css";
const readSession = (key, fallback) => {
  try { return JSON.parse(sessionStorage.getItem(key)) ?? fallback; } catch { return fallback; }
};
const saveSession = (key, value) => { try { sessionStorage.setItem(key, JSON.stringify(value)); } catch {} };
const cx = (...parts) => parts.filter(Boolean).join(" ");
const prefersDark = matchMedia("(prefers-color-scheme: dark)");
function syncTheme() { document.body.toggleAttribute("data-ds-dark-theme", prefersDark.matches); }
syncTheme();
prefersDark.addEventListener("change", syncTheme);
const hash = new URLSearchParams(location.hash.slice(1));
if (hash.has("key")) {
  sessionStorage.setItem("inkharbor-access", hash.get("key"));
  history.replaceState(null, "", location.pathname);
}
const token = sessionStorage.getItem("inkharbor-access") || "";
async function api(path, method = "GET", data, signal) {
  const request = () => fetch("/api/" + path, {
    method,
    headers: {
      ...(token ? { Authorization: "Bearer " + token } : {}),
      ...(data !== undefined ? { "Content-Type": "application/json" } : {}),
    },
    body: data === undefined ? undefined : JSON.stringify(data),
    signal,
    keepalive: method === "POST" && path.includes("/terminal/") && path.endsWith("/close"),
  });
  let r;
  try { r = await request(); } catch (e) {
    if (method !== "GET" || signal?.aborted) throw e;
    // Retry only an idempotent read on a transient loopback socket failure.
    await new Promise(resolve => setTimeout(resolve, 200)); r = await request();
  }
  let j;
  try {
    j = await r.json();
  } catch {
    throw Error("本机工作台没有响应，请重新双击 CC Frontstage。");
  }
  if (!r.ok) {
    const e = Error(j.error || "操作没有完成。");
    e.status = r.status;
    throw e;
  }
  return j;
}
async function fetchPreview(path, signal) {
  const r = await fetch("/api/" + path, { signal, headers: token ? { Authorization: "Bearer " + token } : {} });
  if (!r.ok || !r.headers.get("Content-Type")?.startsWith("image/")) throw Error("图片无法加载。");
  return r.blob();
}
function orderMessages(rows) {
  const users = new Set(rows.filter(row => row.role === "user").map(row => row.id));
  const after = new Map(), base = [];
  for (const row of rows) {
    const replyTo = row.role === "assistant" && row.meta?.replyTo;
    if (users.has(replyTo)) after.set(replyTo, [...(after.get(replyTo) || []), row]);
    else base.push(row);
  }
  // A queued terminal receipt may be published before the prior typed prompt.
  // Mirror the persisted ordering for the live view before attaching replies.
  const ordered = [];
  for (let i = 0; i < base.length;) {
    if (base[i].meta?.source !== "terminal") { ordered.push(base[i++]); continue; }
    let end = i + 1;
    while (end < base.length && base[end].meta?.source === "terminal") end++;
    for (const row of base.slice(i, end).sort((a, b) => a.created - b.created)) ordered.push(row);
    i = end;
  }
  return ordered.flatMap(row => [row, ...(after.get(row.id) || [])]);
}
const samples = [
  {
    title: "帮我写一段文字",
    sub: "从一个想法开始起草",
    icon: Feather,
    color: "olive",
    prompt: "请帮我起草一段文字。用途是：",
  },
  {
    title: "读懂一份材料",
    sub: "提炼重点，解释难点",
    icon: BookOpen,
    color: "clay",
    prompt: "请阅读我添加的材料，用通俗的话总结三个重点。",
  },
  {
    title: "理清一件事情",
    sub: "把想法拆成具体步骤",
    icon: Waypoints,
    color: "slate",
    prompt: "请和我一起梳理这件事，把它拆成可以执行的步骤：",
  },
];
const NO_MATCHES = Object.freeze({});
// Measure the actual editor, not the number of newlines (CJK and wrapped lines
// both count). A width observer handles panel/sidebar changes without feedback
// from the textarea's own height. No draft or composition state is mutated.
function useComposerHeight(input, text, visible) {
  const measure = useCallback(() => {
    const el = input.current;
    if (!el) return;
    const scroll = el.scrollTop;
    el.style.height = "auto";
    el.style.height = `${el.scrollHeight + el.offsetHeight - el.clientHeight}px`;
    el.scrollTop = scroll;
  }, [input]);
  useLayoutEffect(measure, [measure, text, visible]);
  useLayoutEffect(() => {
    const el = input.current;
    if (!el || !visible) return;
    let width = el.offsetWidth;
    const observer = new ResizeObserver(() => {
      if (width !== el.offsetWidth) { width = el.offsetWidth; measure(); }
    });
    observer.observe(el);
    window.addEventListener("resize", measure);
    el.addEventListener("compositionupdate", measure);
    return () => {
      observer.disconnect();
      window.removeEventListener("resize", measure);
      el.removeEventListener("compositionupdate", measure);
    };
  }, [input, measure, visible]);
}

const EMPTY = { text: "", files: [], quotes: {}, model: "default", effort: "auto" };
const effortNames = {
  auto: "自动",
  low: "低",
  medium: "中",
  high: "高",
  xhigh: "超高",
  max: "最高",
};
const fallbackModels = { default: null, sonnet: null, opus: null, haiku: null };
function modelLabels(rows, saved) {
  return Object.fromEntries(Object.entries(saved && !Object.hasOwn(rows, saved) ? {...rows, [saved]: null} : rows).map(([key, id]) =>
    [key, key === "default" ? `跟随 CLI · ${id || "型号未报告"}` : id || `${key}（型号未报告）`]));
}
function Mark({ small = false }) {
  return (
    <img className={"mark " + (small ? "small" : "")} src="/mark.svg" alt="" draggable={false} />
  );
}
const ModalFeedback = createContext("");
function Modal({ title, eyebrow, close, children, className, reserveFeedback = false, closeOnBackdrop = true }) {
  const r = useRef(null);
  const feedback = useContext(ModalFeedback);
  useEffect(() => {
    const d = r.current;
    d.showModal();
    d.querySelector("[data-question-autofocus]")?.focus();
    return () => {
      if (d.open) d.close();
    };
  }, []);
  return (
    <dialog
      ref={r}
      className={className}
      aria-label={title}
      onCancel={(e) => {
        e.preventDefault();
        close();
      }}
      onClick={(e) => {
        if (closeOnBackdrop && e.target === r.current) close();
      }}
    >
      <div className={cx("dshDialogShell", reserveFeedback && "dshDialogHasFeedback")}>
        <div className="modaltop">
          <div>
            <span className="eyebrow">{eyebrow || "WORKSPACE"}</span>
            <h2>{title}</h2>
          </div>
          <button className="icon" aria-label="关闭弹窗" onClick={close}>
            <X />
          </button>
        </div>
        <section className="modalCard">{children}</section>
        <div className="modalFeedback" role="status">{feedback}</div>
      </div>
    </dialog>
  );
}
function OpenLinkDialog({ open, close }) {
  const [value, setValue] = useState("");
  const [error, setError] = useState("");
  const [opening, setOpening] = useState(false);
  async function submit(e) {
    e.preventDefault();
    if (opening) return;
    const target = parseRef(value.trim());
    if (!target) {
      setError("请粘贴完整的 CC Frontstage 会话或消息链接，不要使用浏览器启动地址。");
      return;
    }
    setOpening(true);
    try { await open(target); }
    finally { setOpening(false); }
  }
  return (
    <Modal title="打开 CC Frontstage 链接" close={close}>
      <p className="desc">粘贴从 CC Frontstage 复制的会话链接，直接打开整段对话。也可以打开旧的消息链接。</p>
      <form onSubmit={submit}>
        <label className="fieldlabel">
          会话或消息链接
          <input
            type="text" autoFocus autoComplete="off" spellCheck={false} maxLength={160}
            placeholder="inkharbor://session/…" value={value} readOnly={opening}
            aria-invalid={!!error} aria-describedby={error ? "open-link-error" : undefined}
            onChange={e => { setValue(e.target.value); setError(""); }}
          />
        </label>
        {error && <p id="open-link-error" className="notebox warn" role="alert">{error}</p>}
        <div className="modalactions">
          <button type="button" className="quiet" onClick={close}>取消</button>
          <button type="submit" className="primary" disabled={!value.trim() || opening}>
            {opening ? "正在打开…" : "打开链接"}
          </button>
        </div>
      </form>
    </Modal>
  );
}
function Welcome({ choose, health, setup }) {
  return (
    <div className="welcomeScroll">
      <div className="welcome">
        <div className={cx(heroCss.headline, "dshHeroTitle")}>
          <span className={heroCss.fishHitbox}><Mark /></span>
          <div className={heroCss.titleGroup}><h1>今天，想从哪里开始？</h1></div>
        </div>
        <div className="suggestlabel">
          <span>试试这样开始</span>
          <i />
        </div>
        <div className="suggestions">
          {samples.map((s, i) => (
            <button
              key={s.title}
              onClick={() => choose(s.prompt)}
              className="suggest"
            >
              <div className="suggesttop">
                <span className={"tile " + s.color}>
                  <s.icon size={19} />
                </span>
                <ArrowUpRight size={15} />
              </div>
              <strong>{s.title}</strong>
              <small>{s.sub}</small>
            </button>
          ))}
        </div>
        {health && !health.ready && (
          <div className="starttip">
            <div>
              <Settings2 size={17} />
              <span>
                {health.cli
                  ? `Claude Code 已安装，还需确认 ${health.provider} 配置。`
                  : "开始前，请先安装并配置 Claude Code。"}
              </span>
            </div>
            <button onClick={setup}>
              设置连接
              <ArrowRight size={14} />
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
function exportChat(c) {
  const s = [
    "# " + c.title,
    "",
    ...c.messages.flatMap((m) => [
      "## " + (m.role === "user" ? "你" : "Claude"),
      "",
      m.text,
      ...(m.files.length ? ["", "材料：" + m.files.join("、")] : []),
      ...(m.quotes?.length ? ["", `发送时附上了 ${m.quotes.length} 段引用原文`] : []),
      ...(m.note ? ["", m.note] : []),
      "",
    ]),
  ].join("\n");
  const u = URL.createObjectURL(
    new Blob(["\ufeff", s], { type: "text/markdown;charset=utf-8" }),
  );
  const a = document.createElement("a");
  a.href = u;
  a.download =
    (c.title.replace(/[<>:"/\\|?*\x00-\x1f]/g, "_").slice(0, 50) || "对话") +
    ".md";
  a.click();
  setTimeout(() => URL.revokeObjectURL(u), 1000);
}
function App() {
  const [health, H] = useState(null),
    [list, L] = useState([]),
    [projects, PS] = useState([]),
    [sidebar, setSidebar] = useState(null),
    [listView, setListView] = useState(DEFAULT_VIEW),
    [matched, setMatched] = useState(null),
    [popup, setPopup] = useState(null),
    [panelState, setPanelState] = useState(() => readSession("inkharbor-dsh-views", {})),
    [jump, setJump] = useState(null),
    [sideCollapsed, setSideCollapsed] = useState(() => readSession("inkharbor-dsh-rail", false)),
    [detailsWidth, setDetailsWidth] = useState(() => readSession("inkharbor-details-width", null)),
    [terminalView, setTerminalView] = useState(null),
    [pendingTerminalTurns, setPendingTerminalTurns] = useState({}),
    [optionNotes, setOptionNotes] = useState({}),
    [runView, setRunView] = useState(null),
    [sideWidth, setSideWidth] = useState(() => readSession("inkharbor-dsh-width", 258)),
    [task, setTask] = useState(null),
    [sidebarPending, setSidebarPending] = useState(() => new Set()),
    [baseEffort, BE] = useState("auto"),
    [conversationMode, setConversationMode] = useState("terminal"),
    [prefSaving, PF] = useState(false),
    [project, PR] = useState(null),
    [projectPath, PP] = useState(""),
    [projectError, PE] = useState(""),
    [picking, PK] = useState(false),
    [cid, C] = useState(null),
    [detail, D] = useState(null),
    [drafts, W] = useState(() => Object.fromEntries(Object.entries(readSession("inkharbor-drafts", {})).map(([key, row]) => [key, { ...row, files: [] }]))),
    [skillCatalogs, setSkillCatalogs] = useState({}),
    [baseAccess, setBaseAccess] = useState("manual"),
    [pendingAccess, setPendingAccess] = useState({}),
    [fullConfirmed, setFullConfirmed] = useState(false),
    [fullRequest, setFullRequest] = useState(null),
    [runIndex, setRunIndex] = useState(null),
    [approvalFocus, setApprovalFocus] = useState(null),
    [deferredApprovals, setDeferredApprovals] = useState(() => new Set()),
    [questionDrafts, setQuestionDrafts] = useState({}),
    [approvalBusy, setApprovalBusy] = useState(""),
    [query, Q] = useState(""),
    [modal, M] = useState(""),
    [toast, T] = useState(""),
    [anchor, setAnchor] = useState(null),
    [trail, setTrail] = useState([]),
    [manualLink, setManualLink] = useState(""),
    [preview, setPreview] = useState(null),
    [fatal, F] = useState(""),
    [mobile, MB] = useState(false),
    [posting, P] = useState(false),
    [readingKeys, setReadingKeys] = useState(() => new Set()),
    [checking, CK] = useState(false),
    [release, setRelease] = useState(null),
    [updateBusy, setUpdateBusy] = useState(""),
    [desktopPrefs, setDesktopPrefs] = useState(null),
    [desktopSaving, setDesktopSaving] = useState(false),
    [noticeText, setNoticeText] = useState(""),
    [updateFocus, setUpdateFocus] = useState(0),
    [updateNote, setUpdateNote] = useState(""),
    [updating, setUpdating] = useState(false),
    [rename, RN] = useState(""),
    [drag, DR] = useState(false),
    [shutdown, SD] = useState(false),
    [stopping, ST] = useState(false);
  const selected = useRef(null),
    navEpoch = useRef(0),
    healthEpoch = useRef(0),
    pendingHealth = useRef(0),
    listEpoch = useRef(0),
    fileReads = useRef(new Set()),
    pasteFallback = useRef(null),
    sidebarWrites = useRef(new Set()),
    optionWrites = useRef(new Map()),
    permissionWrite = useRef(null),
    detailsDrag = useRef(null),
    tref = useRef(null),
    searchInput = useRef(null),
    chatHeading = useRef(null),
    input = useRef(null),
    attach = useRef(null),
    busy = useRef(false),
    skillRequests = useRef(new Map()),
    approvalPosting = useRef(null),
    mounted = useRef(true);
  const thisProject = projects.find((p) => p.id === project) || (detail?.workspace?.id === project ? detail.workspace : null),
    projectName = thisProject?.name || "普通对话";
  const dk = cid || "_new:" + (project || "personal"),
    draft = {
      ...EMPTY,
      model: detail?.model || "default",
      effort: detail?.effort || baseEffort,
      ...(drafts[dk] || {}),
    };
  const [modelRows, setModelRows] = useState(null), [catalogRevision, refreshModels] = useState(0);
  const modelKey = JSON.stringify([project, health?.routeId, catalogRevision]);
  useEffect(() => {
    if (!health?.cli) return;
    let live = true;
    api("models", "POST", {project})
      .then(r => { if (live) setModelRows({key:modelKey, rows:r.models}); })
      .catch(() => { if (live) setModelRows(null); });
    return () => { live = false; };
  }, [modelKey, health?.cli]);
  const modelNames = React.useMemo(() => modelLabels(modelRows?.key === modelKey ? modelRows.rows : fallbackModels, draft.model), [modelRows, modelKey, draft.model]);
  const access = pendingAccess[dk]?.value || (cid ? detail?.access || "manual" : baseAccess);
  const permissionModes = health?.permissionModes?.length ? health.permissionModes : ["manual"];
  const legacyPermissions = permissionModes.includes(access) ? [] : [access];
  const skillKey = `${project || "personal"}:${health?.routeId || "unconfirmed"}`;
  const skillCatalogue = skillCatalogs[skillKey];
  const runs = runIndex?.runs ?? health?.activeRuns ?? [];
  const busyIds = new Set(runs.map(run => run.chat));
  const runningIds = new Set([...runs.filter(run => run.phase === "generating").map(run => run.chat), ...(runIndex?.terminalRunningChats || [])]);
  const terminalChats = runIndex?.terminalChats ?? health?.terminalChats ?? [];
  const terminalActiveChats = runIndex?.terminalActiveChats || [];
  const approvalQueue = runs.flatMap(run => (run.approvals || []).map(item => ({ ...item, run: run.id, chat: run.chat })))
    .sort((a, b) => a.at - b.at);
  const requestedApproval = !modal && (approvalQueue.find(item => item.id === approvalFocus) ||
    approvalQueue.find(item => item.chat === cid && !deferredApprovals.has(item.id)));
  const questionId = requestedApproval?.tool === "AskUserQuestion" ? requestedApproval.id : null;
  useEffect(() => {
    if (!runIndex) return;
    const pending = new Set(runIndex.runs.flatMap(run => (run.approvals || []).map(item => item.id)));
    setQuestionDrafts(old => {
      const ids = Object.keys(old);
      return ids.every(id => pending.has(id)) ? old : Object.fromEntries(ids.filter(id => pending.has(id)).map(id => [id, old[id]]));
    });
  }, [runIndex]);
  const sessionView = panelState[cid]?.view || "chat";
  const defaultTerminalPanel = conversationMode === "terminal" && !!cid && terminalChats.includes(cid);
  const detailsMode = panelState[cid]?.details ?? (defaultTerminalPanel ? "open" : "");
  const detailsTab = panelState[cid]?.detailsTab || (defaultTerminalPanel ? "terminal" : "details");
  const term = query.trim();
  const snippets = matched?.term === term ? matched.results : NO_MATCHES;
  const setView = (view, id = cid) => { if (id) setPanelState(prev => ({ ...prev, [id]: { ...prev[id], view } })); };
  const showDetails = value => { if (cid) setPanelState(prev => ({ ...prev, [cid]: { ...prev[cid], details: value } })); };
  const showDetailsTab = tab => setPanelState(prev => ({ ...prev, [cid]: { ...prev[cid], detailsTab: tab } }));
  const revealCodex = () => { if(cid)setPanelState(prev=>({...prev,[cid]:{...prev[cid],details:prev[cid]?.details||'open',detailsTab:'codex'}})); };
  const codexFocus = useRef(null);
  useEffect(()=>{if(!runIndex)return; const next=runIndex.codexFocus||{}; const last=codexFocus.current; codexFocus.current=next;
    if(last) for(const [id,n] of Object.entries(next)) if(n>(last[id]||0)) setPanelState(prev=>({...prev,[id]:{...prev[id],details:prev[id]?.details||'open',detailsTab:'codex'}}));
  },[runIndex]);
  const revealTerminal = useCallback((id = cid) => setPanelState(prev => ({ ...prev, [id]: { ...prev[id],
    details: prev[id]?.details || "open", detailsTab: "terminal" } })), [cid]);
  const popRef = useRef(null);
  popRef.current = popup;
  const closePopup = useCallback((focus = false) => {
    const trigger = popRef.current?.trigger;
    setPopup(null);
    if (focus && trigger?.isConnected) trigger.focus({ preventScroll: true });
  }, []);
  const refs = React.useMemo(() => draftRefs(draft.text), [draft.text]);
  const titles = React.useMemo(() => new Map(list.map(c => [c.id, c.title])), [list]);
  const readingFiles = readingKeys.has(dk);
  const activeInfo = runs.find(run => run.chat === cid);
  const active = activeInfo?.id || detail?.active;
  const currentRun = active && runView?.id === active ? runView : null;
  const runPhase = currentRun?.phase ?? activeInfo?.phase ?? detail?.activePhase ?? "generating";
  const printGenerating = active && runPhase === "generating" && currentRun?.state !== "done";
  const printWorking = !!(active && (printGenerating || runPhase === "background"));
  if (active && cid) busyIds.add(cid);
  if (printGenerating && cid) runningIds.add(cid);
  const background = currentRun?.background || [];
  const hasActivity = busyIds.size > 0 || terminalActiveChats.length > 0;
  const otherRuns = runs.filter(run => run.chat !== cid);
  // Until the initial session/project and its detail are restored there is no
  // stable draft target. Do not let an early Enter silently drop a turn.
  const composerRestoring = !sidebar || (!!cid && detail?.id !== cid);
  const terminalBusy = !!cid && terminalChats.includes(cid);
  const nativeConversation = terminalBusy || (conversationMode === "terminal" && !active);
  const terminalLease = terminalBusy && detail?.id === cid ? detail.terminalLease : null;
  const pendingTerminalTurn = pendingTerminalTurns[cid];
  function saveTerminalTurn(id, entry) {
    setPendingTerminalTurns(old => {
      if (entry) return { ...old, [id]: entry };
      if (!old[id]) return old;
      const next = { ...old }; delete next[id]; return next;
    });
  }
  const nativeTerminal = terminalLease && terminalView?.lease === terminalLease ? terminalView : null;
  const terminalRunning = nativeTerminal && !nativeTerminal.sessionChanged &&
    ["busy", "running", "working", "waiting_for_input", "needs_attention", "blocked", "waiting"].includes(nativeTerminal.status);
  const nativeModelNotice = "原生 /model 会同时设为 Claude Code 新会话的默认模型。";
  const terminalPromptReady = !!nativeTerminal?.inputReady;
  const terminalWaiting = nativeTerminal && ["waiting", "waiting_for_input", "blocked", "needs_attention"].includes(nativeTerminal.status);
  useEffect(() => {
    if (terminalWaiting) revealTerminal();
  }, [terminalWaiting, terminalLease, revealTerminal]);
  const notify = useCallback((s) => {
    T(s);
    clearTimeout(tref.current);
    tref.current = setTimeout(() => T(""), 4200);
  }, []);
  const [log, setLog] = useState(null);
  const latestReceipt = runIndex?.codexLog?.[cid];
  const receipts = log?.cid === cid ? log?.rows : undefined;
  const after = receipts?.at(-1)?.id || 0;
  useEffect(() => {
    if (!latestReceipt || after >= latestReceipt) return;
    const ctrl = new AbortController();
    api(`chats/${cid}/codex/log`, 'POST', {after}, ctrl.signal).then(({rows}) => {
      if (!ctrl.signal.aborted) setLog({cid, rows: [...(receipts || []), ...rows]});
    }).catch(e => { if (!ctrl.signal.aborted) notify(e.message); });
    return () => ctrl.abort();
  }, [cid, latestReceipt, after]);
  const lastNotice = useRef();
  useEffect(() => {
    if (!runIndex) return;
    const next = runIndex.codexNotice;
    if (next && lastNotice.current !== undefined && next.id !== lastNotice.current) notify(next.body);
    lastNotice.current = next?.id || 0;
  }, [runIndex?.codexNotice?.id, !!runIndex, notify]);
  const canEditSlash = !composerRestoring && !posting && !readingFiles && !modal && !requestedApproval;
  function fetchSkills(force = false) {
    if (!health?.cli || !health.skillsAvailable) return Promise.resolve(null);
    if (skillRequests.current.has(skillKey)) return skillRequests.current.get(skillKey);
    if (!force && skillCatalogue?.status === "ready") return Promise.resolve(skillCatalogue);
    const key = skillKey;
    setSkillCatalogs(old => ({ ...old, [key]: { ...old[key], status: "loading" } }));
    const result = api("skills/catalog", "POST", { project }).then(data => {
      const state = { ...data, status: "ready" };
      if (mounted.current) setSkillCatalogs(old => ({ ...old, [key]: state }));
      return state;
    }).catch(e => {
      if (mounted.current) setSkillCatalogs(old => ({ ...old, [key]: { status: "error", skills: [], note: e.message } }));
      return null;
    }).finally(() => skillRequests.current.delete(key));
    skillRequests.current.set(key, result);
    return result;
  }
  useComposerHeight(input, draft.text, true);
  const slash = useSlashMenu({
    text: draft.text, draftKey: dk, enabled: canEditSlash, input, onChange: updateText, notify,
    nativeOnly: nativeConversation || printWorking, terminal: nativeConversation,
    nativeCommands: health?.slashCommands || [],
    models: modelNames, efforts: Object.fromEntries(["auto", ...(health?.efforts || [])].map(key => [key, effortNames[key]])),
    skillRows: skillCatalogue?.skills || [], skillStatus: !health?.cli || !health.skillsAvailable ? "unavailable" : skillCatalogue?.status,
    skillNote: skillCatalogue?.note || (!health?.cli ? "未找到 CLI。" : !health.skillsAvailable ? "当前 CLI 版本暂不支持读取 Skills。" : ""),
    refreshSkills: () => fetchSkills(true),
  });
  useEffect(() => {
    if (canEditSlash && (slash.open || slash.intent) && !skillCatalogue && health?.cli && health.skillsAvailable) fetchSkills();
  }, [canEditSlash, slash.open, slash.intent?.name, skillKey, skillCatalogue, health?.cli, health?.skillsAvailable]);
  const indentedSkill = !nativeConversation && !printWorking && !!slash.intent?.indented;
  const commandHint = indentedSkill
    ? `/${slash.intent.name} 前有空白。请选择「执行 Skill」或「按原文发送」。`
    : slash.intent?.entry?.hint;
  const patch = (obj, key = dk) =>
    W((old) => ({
      ...old,
      [key]: {
        ...EMPTY,
        model: detail?.model || "default",
        effort: detail?.effort || baseEffort,
        ...old[key],
        ...obj,
      },
    }));
  const healthRefresh = useCallback(async (force = false) => {
    // Only explicit rechecks probe the CLI. Always read the canonical health
    // snapshot afterwards (it also carries desktop and updater state).
    if (force) await api("check", "POST", {});
    const epoch = ++healthEpoch.current;
    ++pendingHealth.current;
    try {
      const h = await api("health");
      if (mounted.current && epoch === healthEpoch.current) H(h);
      if (mounted.current && force) refreshModels(n => n + 1);
      return h;
    } finally { --pendingHealth.current; }
  }, []);
  const listRefresh = useCallback(async () => {
    const epoch = ++listEpoch.current;
    const r = await api("chats");
    if (mounted.current && epoch === listEpoch.current) L(r.chats);
    return r.chats;
  }, []);
  const projectRefresh = useCallback(async () => { const p = await api("projects"); PS(p.projects); return p.projects; }, []);
  const markRead = useCallback(async (id, unread) => {
    await api(`chats/${id}`, "PATCH", { unread });
    L(old => old.map(c => c.id === id ? { ...c, unread } : c));
    D(old => old?.id === id ? { ...old, unread } : old);
  }, []);
  const load = useCallback(async (id) => {
    if (!id) return;
    const d = await api("chats/" + id);
    const legacy = readSession("inkharbor-permission-selections", {});
    if (legacy?.[id]) {
      if (d.access == null && typeof legacy[id].mode === "string") {
        try { d.access = (await api(`chats/${id}/options`, "POST", { key: "access", value: legacy[id].mode, migrate: true })).access; }
        catch {} // An old per-window choice is optional, including unconfirmed full access.
      }
      delete legacy[id]; saveSession("inkharbor-permission-selections", legacy);
    }
    if (mounted.current && selected.current === id) D(d);
    return d;
  }, []);
  const pick = useCallback(
    (id, pid, visit = {}) => {
      ++navEpoch.current;
      if (!visit.internal) setTrail([]);
      setAnchor(visit.mid ? { mid: visit.mid, epoch: navEpoch.current } : null);
      setJump(null);
      if (id && visit.internal) setView("chat", id);
      if (pid !== undefined) {
        PR(pid);
        sessionStorage.setItem("inkharbor-project", pid || "");
      }
      const entry = selected.current !== id;
      selected.current = id;
      C(id);
      D(visit.detail || null);
      MB(false);
      setPopup(null);
      ST(false);
      try {
        sessionStorage.setItem("inkharbor-chat", id || "");
      } catch {}
      if (id) (visit.detail ? Promise.resolve(visit.detail) : load(id)).then(d => {
        if (entry && !visit.retainUnread && d?.unread && mounted.current && selected.current === id) return markRead(id, false);
      }).catch(e => notify(e.message));
    },
    [load, notify, markRead],
  );
  useEffect(() => {
    mounted.current = true;
    let alive = true;
    (async () => {
      try {
        const [h, l, res, prefs, layout, mode] = await Promise.all([
          healthRefresh(),
          listRefresh(),
          api("projects"),
          api("preferences"),
          api("sidebar"), api("sidebar/view"),
        ]);
        if (!alive) return;
        PS(res.projects);
        BE(prefs.defaultEffort); setBaseAccess(prefs.defaultAccess || "manual"); setFullConfirmed(!!prefs.fullAccessConfirmed);
        setConversationMode(prefs.conversationMode || "terminal");
        setDetailsWidth(old => old ?? (Number(prefs.detailsWidth) || 0));
        setSidebar(layout); setListView(mode);
        const pref = prefs.lastProject || "",
          remembered = sessionStorage.getItem("inkharbor-project") ?? pref;
        const chosen =
          res.projects.find((p) => p.id === remembered)?.id || null;
        const last = sessionStorage.getItem("inkharbor-chat");
        const id =
          l.find((x) => x.id === last)?.id ||
          (last === null
            ? h.activeRuns?.[0]?.chat || l.find((c) => !c.archived && (c.project || null) === chosen)?.id
            : null);
        pick(
          id || null,
          (id ? l.find((c) => c.id === id)?.project : chosen) || null,
          { retainUnread: !!last && id === last },
        );
        if (res.projects.length) api("projects/refresh-known", "POST", {}).then(async r => {
          if (alive && (r.added || r.updated)) { await listRefresh(); if(selected.current) await load(selected.current); }
        }).catch(() => {}); // A disconnected project can still be refreshed explicitly.
      } catch (e) {
        if (alive) F(e.message);
      }
    })();
    const visible = () => document.visibilityState === "visible";
    const refreshRoute = () => healthRefresh().catch(() => {});
    // WebView2 can emit both events when restoring from the tray. A wakeup
    // must read again even if a pre-switch GET is still in flight.
    let wakeTimer;
    const onWake = () => {
      clearTimeout(wakeTimer);
      if (visible()) wakeTimer = setTimeout(refreshRoute, 50);
    };
    window.addEventListener("focus", onWake);
    document.addEventListener("visibilitychange", onWake);
    const routeTimer = setInterval(() => {
      if (visible() && !pendingHealth.current) refreshRoute();
    }, 3000);
    const listTimer = setInterval(() => {
      if (visible()) listRefresh().catch(() => {});
    }, 20000);
    return () => {
      alive = false;
      mounted.current = false;
      ++healthEpoch.current;
      window.removeEventListener("focus", onWake);
      document.removeEventListener("visibilitychange", onWake);
      clearTimeout(wakeTimer);
      clearInterval(routeTimer);
      clearInterval(listTimer);
    };
  }, []);
  useEffect(() => {
    const ctl = new AbortController();
    let rev = -1, previous = [];
    (async () => {
      while (!ctl.signal.aborted) {
        try {
          const index = await api(`runs?after=${rev}`, "GET", undefined, ctl.signal);
          if (ctl.signal.aborted) break;
          rev = index.rev;
          setRunIndex(index);
          if (previous.map(row => row.id).join() !== index.runs.map(row => row.id).join()) {
            listRefresh().catch(() => {});
          }
          previous = index.runs;
        } catch {
          if (!ctl.signal.aborted) await new Promise(resolve => setTimeout(resolve, 1200));
        }
      }
    })();
    return () => ctl.abort();
  }, [listRefresh]);
  useEffect(() => {
    const run = active;
    if (!run || !cid) return;
    const ctl = new AbortController();
    let rev = -1;
    if (detail?.active !== run) load(cid).catch(() => {});
    (async () => {
      while (!ctl.signal.aborted) {
        try {
          const r = await api(`runs/${run}?after=${rev}`, "GET", undefined, ctl.signal);
          if (ctl.signal.aborted) break;
          rev = r.rev;
          setRunView({ id: run, phase: r.phase, state: r.state, background: r.background, note: r.backgroundNote });
          D(old => {
            if (old?.id !== r.chat || old.active && old.active !== run) return old;
            const rows = new Map(old.messages.map(m => [m.id, m]));
            for (const m of r.messages) {
              const previous = rows.get(m.id);
              if (!previous && !m.role) continue;
              rows.set(m.id, { ...previous, ...m });
            }
            const reply = rows.get(r.message);
            if (reply) rows.set(reply.id, { ...reply, meta: { ...reply.meta, awaitingApproval: !!r.approvals?.length } });
            return { ...old, activePhase: r.phase, messages: orderMessages([...rows.values()]) };
          });
          if (r.state !== "running") {
            ST(false);
            if (selected.current === r.chat && document.visibilityState === "visible") await markRead(r.chat, false);
            await Promise.allSettled([load(r.chat), listRefresh()]);
            break;
          }
        } catch (e) {
          if (ctl.signal.aborted) break;
          if (e.status === 404) {
            load(cid).catch(() => {});
            break;
          }
          await new Promise(resolve => setTimeout(resolve, 1200));
        }
      }
    })();
    return () => ctl.abort();
  }, [active, cid, load, listRefresh, markRead]);
  useEffect(() => {
    if (!terminalBusy || !cid) return;
    if (!terminalLease) { load(cid).catch(() => {}); return; }
    const ctl = new AbortController();
    let rev = 0, initial = !detail?.nativeReady;
    (async () => {
      while (!ctl.signal.aborted) {
        try {
          const r = await api(`chats/${cid}/terminal/${terminalLease}/snapshot`, "POST", { after: rev }, ctl.signal);
          if (ctl.signal.aborted) break;
          const changed = rev !== r.rev;
          rev = r.rev;
          if (changed) setTerminalView({ lease: terminalLease, status: r.status, sessionChanged: r.sessionChanged, background: r.background, inputReady: r.inputReady, pendingOptions: r.pendingOptions, manualDraft: r.manualDraft });
          if (r.messages.length) {
            D(old => {
              if (old?.id !== cid || old.terminalLease !== terminalLease) return old;
              const rows = new Map(old.messages.map(m => [m.id, m]));
              for (const m of r.messages) rows.set(m.id, m);
              return { ...old, messages: orderMessages([...rows.values()]) };
            });
            if (initial) {
              initial = false;
              await Promise.allSettled([load(cid), listRefresh()]);
            }
          }
          if (r.done) {
            if (r.restartError) notify(r.restartError);
            await Promise.allSettled([load(cid), listRefresh()]);
            break;
          }
        } catch (e) {
          if (ctl.signal.aborted) break;
          if (e.status === 404) { load(cid).catch(() => {}); break; }
          await new Promise(resolve => setTimeout(resolve, 500));
        }
      }
    })();
    return () => ctl.abort();
  }, [terminalBusy, terminalLease, cid, load, listRefresh, notify]);

  function persistDetailsWidth(width) {
    setDetailsWidth(width);
    saveSession("inkharbor-details-width", width);
    api("preferences", "PATCH", { detailsWidth: width }).catch(() => {});
  }
  function resizeDetails(e) {
    const target = e.currentTarget;
    if (e.type === "pointerdown") {
      if (e.button !== 0) return;
      detailsDrag.current = { x: e.clientX, start: target.nextElementSibling.getBoundingClientRect().width, saved: detailsWidth };
      target.setPointerCapture(e.pointerId);
      return;
    }
    const drag = detailsDrag.current;
    if (!drag || !target.hasPointerCapture(e.pointerId)) return;
    if (e.type !== "pointermove") detailsDrag.current = null;
    if (e.type === "pointercancel") { setDetailsWidth(drag.saved); return; }
    if (!drag.moved && Math.abs(drag.x - e.clientX) < 3) return;
    drag.moved = true;
    const width = Math.round(Math.max(248, Math.min(1100, target.parentElement.clientWidth - 258, drag.start + drag.x - e.clientX)));
    if (e.type === "pointerup") persistDetailsWidth(width);
    else setDetailsWidth(width);
  }
  function resizeDetailsKeys(e) {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) return;
    e.preventDefault();
    const current = e.currentTarget.nextElementSibling.getBoundingClientRect().width;
    const bounds = e.currentTarget.parentElement.getBoundingClientRect();
    const width = e.key === "Home" ? 248 : e.key === "End" ? 1100 : current + (e.key === "ArrowLeft" ? 16 : -16);
    persistDetailsWidth(Math.round(Math.max(248, Math.min(1100, bounds.width - 258, width))));
  }
  useEffect(() => { saveSession("inkharbor-dsh-views", panelState); }, [panelState]);
  useEffect(() => { saveSession("inkharbor-dsh-rail", sideCollapsed); }, [sideCollapsed]);
  useEffect(() => { saveSession("inkharbor-dsh-width", sideWidth); }, [sideWidth]);
  useEffect(() => {
    // Never write selected file contents into browser session storage.
    saveSession("inkharbor-drafts", Object.fromEntries(Object.entries(drafts).map(([key, { files, ...row }]) => [key, row])));
  }, [drafts]);
  useEffect(() => {
    if (!term) { setMatched(null); return; }
    const controller = new AbortController();
    const timer = setTimeout(() => {
      api(`sidebar/search?q=${encodeURIComponent(term)}`, "GET", undefined, controller.signal)
        .then(r => { if (!controller.signal.aborted) setMatched({ term, results: r.snippets }); })
        .catch(() => { if (!controller.signal.aborted) setMatched({ term, results: {} }); });
    }, 150);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [term]);
  function toggleSidebar() {
    if (matchMedia("(max-width: 720px)").matches) MB(!mobile);
    else {setSideCollapsed(!sideCollapsed);if(!inDesktop) requestAnimationFrame(()=>document.querySelector(sideCollapsed?'.dshSideToggle':'.dshCollapsedRail button')?.focus());}
  }
  function moveSidebar(e) {
    if (e.button !== 0) return;
    e.currentTarget.setPointerCapture(e.pointerId);
  }
  useEffect(() => {
    const f = e => {
      if (e.defaultPrevented || e.isComposing || e.keyCode === 229) return;
      if (inDesktop && e.altKey && !e.ctrlKey && e.code === "Space") {
        e.preventDefault(); window.chrome.webview.postMessage("frame:menu"); return;
      }
      if (e.key === "Escape") { closePopup(); MB(false); }
      if (modal) return;
      if (e.altKey && !e.ctrlKey && !e.shiftKey && e.code === "KeyL") { e.preventDefault(); openLinkDialog(); }
      if ((e.ctrlKey || e.metaKey) && !e.altKey && e.code === "KeyK") {
        e.preventDefault(); setSideCollapsed(false); if (matchMedia("(max-width: 720px)").matches) MB(true);
        requestAnimationFrame(() => searchInput.current?.focus());
      }
      if (e.ctrlKey && e.altKey && e.code === "KeyN") { e.preventDefault(); newChatIn(thisProject?.listed === 0 ? null : project); }
    };
    window.addEventListener("keydown", f);
    return () => window.removeEventListener("keydown", f);
  });
  // Commands are an enum from the local native shell, never text for Claude.
  const desktopHandler = useRef(null), updateSection = useRef(null);
  const [frame, setFrame] = useState({ zoom: 1, active: true, maximized: false });
  const inDesktop = !!(health?.desktop && window.chrome?.webview);
  const frameAction = cmd => window.chrome.webview.postMessage(`frame:${cmd}`);
  const titlePointer = useRef(null);
  const isCaption = e => !e.target.closest("button,a,input,[tabindex]");
  desktopHandler.current = cmd => {
    if (updating || picking || ["fullAccess", "confirmUpdate"].includes(modal)) return;
    if (cmd === "quit") { requestQuit(); return; }
    if (requestedApproval) return;
    if (cmd === "settings" || cmd === "updates") { M("setup"); MB(false); if (cmd === "updates") setUpdateFocus(v => v + 1); return; }
    if (busy.current) return;
    if (cmd === "project") { openProjects(); return; }
    if (cmd === "new") { M(""); newChatIn(thisProject?.listed === 0 ? null : project); return; }
    if (cmd === "search") { M(""); setSideCollapsed(false); MB(matchMedia("(max-width: 720px)").matches); requestAnimationFrame(() => searchInput.current?.focus()); }
  };
  useEffect(() => {
    const host = window.chrome?.webview;
    if (!health?.desktop || !sidebar || !host) return;
    const receive = e => {
      const m = typeof e.data === "string" && /^frame:([0-9.]+):([01]):([01])$/.exec(e.data);
      if (m) setFrame({ zoom: Number(m[1]) || 1, maximized: m[2] === "1", active: m[3] === "1" });
      else desktopHandler.current(e.data);
    };
    const theme = () => host.postMessage(prefersDark.matches ? "frame:dark" : "frame:light");
    host.addEventListener("message", receive);
    prefersDark.addEventListener("change", theme);
    theme(); host.postMessage("ready");
    return () => { host.removeEventListener("message", receive); prefersDark.removeEventListener("change", theme); };
  }, [health?.desktop, !!sidebar]);
  useEffect(() => { if (updateFocus && updateSection.current) {
    updateSection.current.scrollIntoView({ block: "nearest" }); updateSection.current.querySelector("button")?.focus();
  } }, [updateFocus]);
  useEffect(() => {
    if (!health?.desktop || modal !== "setup") return;
    let alive = true;
    api("desktop/preferences").then(p => { if (alive) setDesktopPrefs(p); }).catch(e => { if (alive) notify(e.message); });
    return () => { alive = false; };
  }, [health?.desktop, modal]);
  function focusComposerSoon(target = input) {
    const epoch = navEpoch.current;
    requestAnimationFrame(() => {
      if (mounted.current && navEpoch.current === epoch) target.current?.focus({ preventScroll: true });
    });
  }
  function updateText(text) {
    const keep = new Set(draftRefs(text).map(r => r.uri));
    patch({ text, quotes: Object.fromEntries(Object.entries(draft.quotes).filter(([uri]) => keep.has(uri))) });
  }
  async function copyRef(uri) {
    const isSession = !parseRef(uri).mid;
    try {
      await navigator.clipboard.writeText(uri);
      notify(isSession ? "已复制会话链接，可在 CC Frontstage 中打开整段对话。" : "已复制消息链接，粘贴到另一段 CC Frontstage 对话即可定位原文。");
    } catch {
      setManualLink({ uri, isSession });
      M("copyRef");
    }
  }
  // Verify existence on the authenticated loopback before changing the view or draft selection.
  async function visitRef(to, from, back = false, onOpened) {
    if (busy.current) return;
    const epoch = ++navEpoch.current;
    try {
      const d = to.cid ? await api("chats/" + to.cid) : null;
      if (epoch !== navEpoch.current || !mounted.current || busy.current) return;
      if (to.mid && !d?.messages.some(m => m.id === to.mid)) {
        throw Object.assign(new Error(), { status: 404 });
      }
      if (!back && !to.mid && to.cid === selected.current) {
        onOpened?.();
        notify("当前已打开这段会话。");
        return;
      }
      setTrail(old => back ? old.slice(0, -1) : [...old.slice(-15), from]);
      Q(to.query || "");
      pick(to.cid, d ? d.project || null : to.project, { internal: true, detail: d, mid: to.mid });
      onOpened?.();
      if (!to.mid) focusComposerSoon(back ? input : chatHeading);
    } catch (e) {
      if (epoch !== navEpoch.current || !mounted.current) return;
      if (back && e.status === 404) setTrail(old => old.slice(0, -1));
      notify(e.status !== 404 ? e.message : to.mid
        ? "找不到引用的消息。原会话可能已删除，或不在这份本机历史中。"
        : "找不到链接对应的会话。它可能已删除，或不在这份本机历史中。");
    }
  }
  function openRef(to, sourceMid = null, onOpened) {
    return visitRef(to, { cid, project, mid: sourceMid, query }, false, onOpened);
  }
  function openLinkDialog() {
    if (busy.current) return;
    ++navEpoch.current;
    M("openLink");
    MB(false);
  }
  async function previewRef(ref) {
    if (busy.current || !ref.mid) return;
    const epoch = ++navEpoch.current;
    try {
      const source = await api(`chats/${ref.cid}/messages/${ref.mid}`);
      if (epoch !== navEpoch.current || busy.current || !mounted.current) return;
      setPreview({ ...source, uri: ref.uri, key: dk, routeName: health?.route }); M("quoteRef");
    } catch (e) { if (epoch === navEpoch.current) notify(e.message); }
  }
  function acceptQuote(start, end) {
    if (!health?.cli || preview?.key !== dk || !refs.some(r => r.uri === preview?.uri)) { M(""); return; }
    patch({ quotes: { ...draft.quotes, [preview.uri]: { start, end } } });
    setPreview(null); M("");
  }
  async function outputAction(chat, mid, file, action, confirm = false) {
    try { await api(`chats/${chat}/messages/${mid}/outputs/${file.id}/${action}`, "POST", confirm ? { confirm: true } : {}); }
    catch (e) {
      if (e.status === 409 && action === "open" && !confirm) {
        setTask({chat, mid, file}); M("openFile");
      } else notify(e.message);
    }
  }
  function outputContext(e, chat, mid, file) {
    setPopup(captureMenu(e, file.id, "output", "输出文件选项", [
      ["打开文件", FileText, () => outputAction(chat, mid, file, "open")],
      ["在文件资源管理器中显示", FolderOpen, () => outputAction(chat, mid, file, "reveal")],
    ]));
  }
  function editOption(key, value) {
    if (composerRestoring) return;
    if (key === "access" && value === "bypassPermissions" && !fullConfirmed) {
      setFullRequest({ key: dk }); M("fullAccess"); return;
    }
    if (key === "access") saveAccess(value);
    else { patch({ [key]: value }); applyOption(key, value); }
  }
  function saveAccess(value) {
    const id = cid, target = dk;
    const selection = { value };
    setPendingAccess(old => ({ ...old, [target]: selection }));
    const previous = [permissionWrite.current, optionWrites.current.get(id)];
    const change = Promise.all(previous).then(async () => {
      try {
        if (!id) {
          const prefs = await api("preferences", "PATCH", { defaultAccess: value });
          setBaseAccess(prefs.defaultAccess);
          return;
        }
        const result = await api(`chats/${id}/options`, "POST", { key: "access", value });
        setBaseAccess(result.access);
        D(old => old?.id === id ? { ...old, access: result.access } : old);
        if (active || terminalBusy) {
          const text = { reconnect: "所选权限下次连接终端生效；当前可在终端按 Shift+Tab 切换。",
            live: "已将权限交给当前 CLI。", next: "权限在下一轮新建 CLI 进程时生效。" }[result.applied];
          setOptionNotes(old => ({ ...old, [id]: { key: "access", text } }));
        }
      } catch (e) { notify(e.message); }
      finally {
        setPendingAccess(old => {
          if (old[target] !== selection) return old;
          const next = { ...old }; delete next[target]; return next;
        });
      }
    });
    permissionWrite.current = change;
    if (id) optionWrites.current.set(id, change);
    change.finally(() => {
      if (permissionWrite.current === change) permissionWrite.current = null;
      if (optionWrites.current.get(id) === change) optionWrites.current.delete(id);
    });
  }
  function applyOption(key, value) {
    const id = cid;
    if (!id) return;
    const field = { model: "模型", effort: "思考深度" }[key];
    const previous = optionWrites.current.get(id) || Promise.resolve();
    const note = text => setOptionNotes(old => ({ ...old, [id]: { key, text } }));
    note(`正在应用${field}…`);
    const change = previous.then(async () => {
      try {
        const { applied } = await api(`chats/${id}/options`, "POST", { key, value });
        if (applied === "pending" || applied === "current") note("");
        else if (applied === "reconnect") note(`${field}选择已保存，将在下次连接时生效。`);
        else if (applied === "live") note(`${field}将在下一次模型请求生效。`);
        else note(`${field}在下一轮新建 CLI 进程时生效。`);
      } catch (e) {
        note(`${e.message} ${field}选择已保留。`);
      }
    });
    optionWrites.current.set(id, change);
    change.finally(() => { if (optionWrites.current.get(id) === change) optionWrites.current.delete(id); });
  }
  async function confirmAccess() {
    if (fullRequest?.key === dk) {
      try {
        await api("preferences", "PATCH", { fullAccessConfirmed: true });
        setFullConfirmed(true);
        saveAccess("bypassPermissions");
      } catch (e) { notify(e.message); }
    }
    setFullRequest(null); M("");
  }
  function showApprovalQueue() {
    if (!approvalQueue.length) return;
    closePopup();
    setApprovalFocus(approvalQueue[0].id);
  }
  function deferApproval() {
    if (!requestedApproval || approvalPosting.current) return;
    setDeferredApprovals(old => new Set([...old, requestedApproval.id]));
    setApprovalFocus(null);
  }
  async function respondApproval(decision, answers) {
    if (!requestedApproval || approvalPosting.current) return;
    const { id, run } = requestedApproval;
    approvalPosting.current = id;
    setApprovalBusy(id);
    const remove = () => {
      setApprovalFocus(old => old === id ? null : old);
      setRunIndex(old => old && { ...old, runs: old.runs.map(row => row.id !== run ? row :
        { ...row, approvals: row.approvals.filter(item => item.id !== id) }) });
    };
    try {
      await api(`runs/${run}/approval/${id}`, "POST", { decision, answers });
      remove();
    } catch (e) {
      notify(e.message);
      if (e.status === 409 || e.status === 404) remove();
    } finally {
      approvalPosting.current = null;
      setApprovalBusy("");
    }
  }
  async function sendToTerminal(nativeCommand) {
    revealTerminal();
    if (!terminalLease) { notify("终端正在连接。"); return; }
    busy.current = true; P(true);
    try {
      await optionWrites.current.get(cid);
      await api(`chats/${cid}/terminal/${terminalLease}/send`, "POST", { text: nativeCommand });
    } catch (e) { notify(e.message); }
    finally { busy.current = false; P(false); }
  }
  async function stopTask(task) {
    try { await api(`runs/${active}/background`, "POST", { task }); }
    catch (e) { notify(e.message); }
  }
  async function send(slashDelivery = null) {
    if (!slashDelivery && draft.text.trim()==='/codex' && !draft.files.length) {
      if (busy.current) return;
        if (cid) { revealCodex(); patch({text:''});return; }
      busy.current=true;
      try {
        await permissionWrite.current; const id=(await api('chats','POST',{project})).id;
        selected.current=id; C(id); sessionStorage.setItem('inkharbor-chat',id);
        W(prev=>({...prev,[dk]:{...draft,text:''},[id]:{...draft,text:''}}));
        setPanelState(prev=>({...prev,[id]:{...prev[id],details:'open',detailsTab:'codex'}}));
        await Promise.all([load(id),listRefresh()]);
      } catch(e) {notify(e.message)} finally {busy.current=false} return;
    }
    if (composerRestoring || busy.current) return;
    if (fileReads.current.has(dk)) { notify("正在读取材料，完成后再发送。"); return; }
    if (!draft.text.trim() && !(nativeConversation && draft.files.length)) {
      if (draft.files.length) notify("请先输入消息；附件不会单独发送。");
      return;
    }
    if (indentedSkill && !slashDelivery) {
      notify("斜杠前有空白：请选择「执行 Skill」或「按原文发送」。"); return;
    }
    if (!indentedSkill && slashDelivery) return;
    const literal = slashDelivery === "literal";
    let skill = null;
    if (!nativeConversation && !printWorking && slash.intent && !literal) {
      const { name, args } = slash.intent;
      const entry = slash.intent.entry;
      if (!name) { slash.show(); return; }
      if (entry?.kind === "local") {
        if (name === "help" || name === "skills" || name === "reload-skills") {
          if (name === "help") slash.showAll();
          else { fetchSkills(name === "reload-skills"); slash.showSkills(); }
          return;
        }
        const value = name === "model" && !Object.hasOwn(entry.values || {}, args.toLowerCase()) ? args : args.toLowerCase();
        if (entry.values) {
          if (!value) { slash.fill(`/${name} `, true); return; }
          const validModel = name === "model" && /^[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,179}(?:\[1[mM]\])?$/.test(value) && !/:\/\/|^(?:sk-|ghp_|github_pat_)/i.test(value);
          if (!Object.hasOwn(entry.values, value) && !validModel) {
            notify(`/${name} 可选：${Object.keys(entry.values).join("、")}。`); return;
          }
          patch({ [name]: value });
          notify(`已设置${name === "model" ? "模型" : "思考深度"}：${entry.values[value] || value}`);
        }
        slash.fill("");
        if (name === "new") newChatIn(thisProject?.listed === 0 ? null : project);
        return;
      }
      skill = entry?.kind === "skill" || indentedSkill ? name : null;
    }
    if (!health?.cli) { M("setup"); return; }
    const quotes = nativeConversation || printWorking ? [] : Object.entries(draft.quotes);
    ++navEpoch.current;
    setAnchor(null); setJump(null); setTrail([]); setView("chat");
    busy.current = true;
    P(true);
    let id = cid;
    const src = dk;
    const body = {
      text: draft.text,
      model: draft.model,
      effort: draft.effort,
      ...(skill ? { skill } : {}),
      ...(printWorking ? { supplement: true } : {}),
      project,
      files: draft.files.map(({ name, data }) => ({ name, data })),
      ...(quotes.length ? { quotedReferences: quotes.map(([uri, q]) => ({ uri, start: q.start, end: q.end })) } : {}),
    };
    try {
      if (!id) {
        await permissionWrite.current;
        id = (await api("chats", "POST", { project })).id;
        selected.current = id;
        C(id);
        sessionStorage.setItem("inkharbor-chat", id);
        W((old) => ({ ...old, [id]: old[src] || EMPTY }));
      }
      await optionWrites.current.get(id);
      saveTerminalTurn(id, null);
      const result = await api("chats/" + id + "/turn", "POST", body);
      if (result.awaitingInput || result.awaitingRestart) {
        saveTerminalTurn(id, { lease: result.terminal, text: body.text, files: draft.files, restart: !!result.awaitingRestart });
        if (result.awaitingInput && selected.current === id) revealTerminal(id);
        await load(id);
        return;
      }
      W((old) => {
        const next = { ...old };
        delete next[src];
        next[id] = { ...EMPTY, model: body.model, effort: body.effort, ...(printWorking ? { quotes: draft.quotes } : {}) };
        return next;
      });
      if (result.terminal && selected.current === id) focusComposerSoon();
      await Promise.all([load(id), listRefresh(), healthRefresh()]);
    } catch (e) {
      notify(e.message);
      if (e.status === 412) {
        await healthRefresh();
        M("setup");
      }
      if (id) {
        await Promise.allSettled([load(id), listRefresh(), healthRefresh()]);
      }
    } finally {
      busy.current = false;
      P(false);
    }
  }
  useEffect(() => {
    if (!pendingTerminalTurn || detail?.id !== cid || posting) return;
    const pending = pendingTerminalTurn;
    if (draft.text !== pending.text || draft.files !== pending.files || !pending.restart && detail.terminalLease !== pending.lease) {
      saveTerminalTurn(cid, null);
    } else if (!terminalWaiting && terminalPromptReady && (pending.restart ? terminalLease !== pending.lease : terminalLease === pending.lease)) {
      saveTerminalTurn(cid, null);
      send();
    }
  }, [pendingTerminalTurn, cid, detail?.id, detail?.terminalLease, posting, draft.text, draft.files,
    terminalWaiting, terminalPromptReady, terminalLease]);
  async function jumpToActive() {
    const target = otherRuns[0]?.chat;
    if (!target) return;
    try {
      const row = list.find(c => c.id === target) || (await listRefresh()).find(c => c.id === target);
      if (row) pick(row.id, row.project || null);
    } catch (e) { notify(e.message); }
  }
  async function stop() {
    if ((!printGenerating && !terminalRunning) || stopping) return;
    ST(true);
    try {
      if (active) await api("runs/" + active + "/stop", "POST", {});
      else {
        await api(`chats/${cid}/terminal/${terminalLease}/interrupt`, "POST", {});
        ST(false);
      }
    } catch (e) {
      notify(e.message);
      ST(false);
    }
  }
  async function addFiles(items, fromClipboard = false, indicateEmpty = false) {
    const key = dk;
    if (composerRestoring || (!fromClipboard && !items?.length) || fileReads.current.has(key) || busy.current) return;
    fileReads.current.add(key); setReadingKeys(new Set(fileReads.current));
    try {
      const remaining = MAX_TOTAL - draft.files.reduce((n, f) => n + f.size, 0);
      const next = fromClipboard
        ? (await api("attachments/paste", "POST", { remaining })).files
        : await readFiles(Array.from(items), remaining);
      if (next.length) patch({ files: [...draft.files, ...next] }, key);
      else if (indicateEmpty) notify("剪贴板中没有本机文件。截图可直接在输入框按 Ctrl+V。");
    } catch (e) {
      notify(e.message);
    } finally {
      fileReads.current.delete(key); setReadingKeys(new Set(fileReads.current));
      if (attach.current) attach.current.value = "";
    }
  }
  function cancelPasteFallback() {
    clearTimeout(pasteFallback.current);
    pasteFallback.current = null;
  }
  function filePasteFallback() {
    if (!health?.fileClipboard) return;
    cancelPasteFallback();
    const epoch = navEpoch.current;
    pasteFallback.current = setTimeout(() => {
      pasteFallback.current = null;
      if (mounted.current && epoch === navEpoch.current && document.hasFocus() && document.activeElement === input.current) {
        addFiles(null, true);
      }
    }, 80);
  }
  function pasteComposer(e) {
    const picked = clipboardFiles(e);
    const types = e.clipboardData?.types || [];
    if (picked.length) {
      cancelPasteFallback(); e.preventDefault(); addFiles(picked);
    } else if (Array.from(types).some(t => t.startsWith("text/") || t === "application/rtf")) {
      // Ordinary clipboard paste belongs entirely to the textarea/browser.
      cancelPasteFallback();
    } else if (e.nativeEvent.isTrusted) filePasteFallback();
  }
  async function checkRelease() {
    setUpdateBusy("check"); setUpdateNote(""); setRelease(null);
    try { const info = await api("updates/check", "POST", {}); setRelease(info);
      setUpdateNote(info.available ? `有新版本 v${info.latest}（${(info.size / 1048576).toFixed(1)} MB）。` : (info.current === info.latest ? `当前已是最新稳定版（v${info.current}）。` : `本机版本 v${info.current} 高于已发布的 v${info.latest}，不会降级。`));
    } catch(e) { setUpdateNote(e.message); } finally { setUpdateBusy(""); }
  }
  async function installRelease() {
    if (!release?.available || updateBusy) return;
    setUpdateBusy("install"); setUpdateNote("正在下载并验证签名，请勿关闭工作台。");
    try { await api("updates/install", "POST", {version: release.latest}); setUpdating(true); M(""); }
    catch(e) { setUpdateNote(e.message); } finally { setUpdateBusy(""); }
  }
  async function recheck() {
    CK(true);
    try {
      const h = await healthRefresh(true);
      notify(
        h.ready
          ? `已识别 ${h.provider} 配置`
          : "已检查；尚未就绪，没有发送模型请求。",
      );
    } catch (e) {
      notify(e.message);
    } finally {
      CK(false);
    }
  }
  async function action(fn) {
    try {
      await fn();
      M("");
      setPopup(null);
    } catch (e) {
      notify(e.message);
    }
  }
  function selectProject(pid) {
    if (busy.current) return;
    ++navEpoch.current;
    PR(pid);
    api("preferences", "PATCH", { lastProject: pid }).catch((e) =>
      notify(e.message),
    );
    Q("");
    if (pid !== project) {
      const next =
        list.find(
          (c) => busyIds.has(c.id) && (c.project || null) === pid,
        ) || list.find((c) => !c.archived && (c.project || null) === pid);
      pick(next?.id || null, pid);
    } else {
      sessionStorage.setItem("inkharbor-project", pid || "");
      MB(false);
    }
    M("");
    PE("");
    PP("");
  }
  async function changeSidebar(kind, id, data) {
    const key = sidebarKey(kind, id);
    const writes = sidebarWrites.current;
    if (!sidebar || writes.has(key)) return false;
    writes.add(key);
    setSidebarPending(new Set(writes));
    try {
      const path = id ? `sidebar/${kind}/${id}` : "sidebar/personal";
      const result = await api(path, "PATCH", data);
      setSidebar(old => {
        if (kind === "personal") return { ...old, personalCollapsed: result.collapsed };
        const next = { ...old[kind] };
        if (result.pinnedAt == null && !result.collapsed) delete next[id];
        else next[id] = kind === "chats" ? result.pinnedAt : result;
        return { ...old, [kind]: next };
      });
      return true;
    } catch (e) {
      notify(e.message);
      return false;
    } finally {
      writes.delete(key);
      setSidebarPending(new Set(writes));
    }
  }
  function newChatIn(pid) {
    if (busy.current) return;
    Q("");
    pick(null, pid);
    focusComposerSoon();
  }
  function openProjects() {
    if (busy.current) return;
    PP("");
    PE("");
    M("projects");
    MB(false);
  }
  async function addProject(native = false) {
    if (picking) return;
    PK(true);
    PE("");
    try {
      const r = await api(
        native ? "projects/pick" : "projects",
        "POST",
        native ? { project } : { path: projectPath },
      );
      if (!r.project) return;
      PS((old) => [r.project, ...old.filter((x) => x.id !== r.project.id)]);
      await listRefresh();
      selectProject(r.project.id);
      if (r.scan?.added) notify(`发现 ${r.scan.added} 个原生会话`);
    } catch (e) {
      PE(e.message);
    } finally {
      PK(false);
    }
  }
  async function updateListView(key, value) {
    try { setListView(await api("sidebar/view", "PATCH", { [key]: value })); }
    catch (e) { notify(e.message); }
  }
  async function reorder(kind, payload) {
    try { await api(`sidebar/order/${kind}`, "POST", payload); await (kind === "chats" ? listRefresh() : projectRefresh()); }
    catch (e) { notify(e.message); }
  }
  async function showProject(pid) {
    try { await api(`projects/${pid}/show`, "POST", {}); }
    catch (e) { notify(e.message); }
  }
  function edit(target, kind) {
    if (busy.current) return;
    setTask(target); RN(target.title || target.name); M(kind);
  }
  async function archiveChat(chat, archived, stopActive = false) {
    if (busy.current) return;
    if (archived && !stopActive && (chat.active || busyIds.has(chat.id) || terminalActiveChats.includes(chat.id))) { setTask(chat); M("archiveActive"); return; }
    try {
      await api(`chats/${chat.id}`, "PATCH", { archived, ...(stopActive ? { stopActive } : {}) });
      if (stopActive) M("");
      if (archived && selected.current === chat.id && listView.archive === "hide") pick(null, thisProject?.listed === 0 ? null : project);
      else if (selected.current === chat.id) await load(chat.id);
      await Promise.all([listRefresh(), healthRefresh()]);
      notify(archived ? "会话已归档，可在列表筛选中恢复。" : "会话已恢复。");
    } catch(e) {
      if (archived && !stopActive && e.status === 409 && e.message.includes("确认停止并归档")) { setTask(chat); M("archiveActive"); }
      else notify(e.message);
    }
  }
  async function requestQuit() {
    try { await api("quit", "POST", {}); SD(true); }
    catch (e) { if (e.status === 409) M("quit"); else notify(e.message); }
  }
  async function copyIdentity(chat) {
    try {
      const { id, native } = await api(`chats/${chat.id}/identity`);
      try { await navigator.clipboard.writeText(id); notify(native ? "已复制原生 Claude Code Session ID。" : "已复制 CC Frontstage 会话 ID（此会话尚无原生 ID）。"); }
      catch { setManualLink({ uri: id, identity: true, native }); M("copyRef"); }
    } catch(e) { notify(e.message); }
  }
  function forkAt(chat, mid = null) { if (!busy.current) { setTask({ ...chat, mid }); M("fork"); } }
  function locate(mid) { if (mid) { setJump({ mid, epoch: Date.now() }); setView("chat"); } else setJump(null); }
  async function saveDesktopPreference(key, checked) {
    setDesktopSaving(true);
    try { setDesktopPrefs(await api("desktop/preferences", "PATCH", { [key]: checked })); }
    catch (err) { notify(err.message); }
    finally { setDesktopSaving(false); }
  }
  async function toggleRead(chat, unread) { try { await markRead(chat.id, unread); } catch(e) { notify(e.message); } }
  const chatActions = {
    pin: (chat, pinned) => changeSidebar("chats", chat.id, { pinned }),
    rename: chat => edit(chat, "rename"), read: toggleRead, fork: forkAt, identity: copyIdentity,
    copy: id => copyRef(sessionUri(id)), show: showProject, archive: archiveChat,
    export: chat => { if (chat.messages?.length) exportChat(chat); else notify("这段会话还没有可导出的消息。"); },
    remove: chat => { setTask(chat); M("delete"); },
  };
  const projectActions = { refresh: async p=>{try{const r=await api(`projects/${p.id}/refresh`,"POST",{});await listRefresh();if(selected.current)await load(selected.current);notify(`刷新完成：新增 ${r.added} 个会话，更新 ${r.updated} 个${r.skipped?`，跳过 ${r.skipped} 个不可读取的记录`:''}`);}catch(e){notify(e.message);}}, rename: p => edit(p, "renameProject"), show: showProject,
    pin: (p, pinned) => changeSidebar("projects", p.id, { pinned }), remove: p => { setTask(p); M("removeProject"); } };
  function openChatMenu(e, chat, fromHeader = false) {
    if (busy.current) return;
    const kind = fromHeader ? "header" : "chat";
    if (popup?.kind === kind && popup.target === chat.id && e.type !== "contextmenu") { closePopup(true); return; }
    const row = list.find(c => c.id === chat.id) || chat;
    const canFork = conversationMode === "print" && !!health?.fork && !!(row.canFork || chat.messages?.some(m => m.canFork));
    const menu = sessionMenu(chat, chatActions, { pinned: sidebar?.chats[chat.id] != null, canFork, fromHeader });
    setPopup(captureMenu(e, chat.id, kind, "会话选项", menu));
  }
  function openProjectMenu(e, p) {
    if (popup?.kind === "project" && popup.target === p.id && e.type !== "contextmenu") { closePopup(true); return; }
    setPopup(captureMenu(e, p.id, "project", "项目选项", projectMenu(p, projectActions, sidebar?.projects[p.id]?.pinnedAt != null)));
  }
  const title = detail?.title || list.find((i) => i.id === cid)?.title || "新对话";
  const connectionLabel = !health ? "正在检测" : health.ready ? "CLI 已就绪" : "连接待设置";
  const headerControls = <>
          <div className="crumb">
            <button className={cx("icon dshSideToggle", headerCss.iconButton)} type="button" onClick={toggleSidebar}
              title={sideCollapsed ? "打开侧栏" : "显示或收起侧栏"} aria-label="打开侧栏" aria-expanded={mobile || !sideCollapsed}><PanelLeft size={17} /></button>
            <button
              className="crumbroot projectCrumb"
              onClick={openProjects}
              disabled={posting}
              aria-label="切换项目"
              title={thisProject ? `${thisProject.name} · ${thisProject.path}` : "选择项目或使用普通对话"}
            >
              <FolderOpen size={16} />
              <span>{projectName}</span>
            </button>
            <span className="sep">/</span>
            <b tabIndex={-1} ref={chatHeading} title={title}>{title}</b>
          </div>
          <div className="righthead">
            {!!approvalQueue.length && <button type="button" className="approvalQueueButton" aria-label={`待审批 ${approvalQueue.length}`} title={`待审批 ${approvalQueue.length}`} onClick={showApprovalQueue}><ShieldCheck size={15}/><span className="approvalLabel">待审批 </span>{approvalQueue.length}</button>}
            <button
              className={"status " + (health?.ready ? "ready" : "")}
              aria-label={connectionLabel} title={connectionLabel} onClick={() => M("setup")}
            ><i /><span className="connectionLabel">{connectionLabel}</span></button>
            {cid && detail && <>
              <button type="button" className="icon" aria-expanded={!!detailsMode} aria-label="会话详情" title="会话详情" onClick={() => showDetails(detailsMode ? "" : "open")}><PanelRight size={18}/></button>
              <button type="button" className="icon" aria-label="对话选项" aria-haspopup="menu" aria-expanded={popup?.kind === "header"} onClick={e => openChatMenu(e, detail, true)}><MoreHorizontal /></button>
            </>}
          </div>
  </>;
  let quoteNumber = 0;
  if (updating) return <main className="locked"><Mark/><h1>正在重启工作台</h1><p>新版本会在新的页面打开，可以关闭此页。若未自动打开，请稍后双击原来的启动文件。</p></main>;
  if (fatal || shutdown)
    return (
      <main className="locked">
        <Mark />
        <h1>{shutdown ? "工作台已退出" : "需要重新打开工作台"}</h1>
        <p>
          {shutdown ? "对话已保存在本机。下次双击 CC Frontstage 即可继续。" : fatal}
        </p>
      </main>
    );
  return (
    <ModalFeedback.Provider value={toast}>
    <div className={cx("shell dshShell", sideCollapsed && "dshRail", inDesktop && "desktopFrame")} style={{
      "--ink-sidebar-width": `${Math.min(410, Math.max(210, Number(sideWidth) || 258))}px`,
      "--frame-inset": `${183 / frame.zoom}px`, "--frame-height": `${42 / frame.zoom}px`,
    }}>
      {inDesktop && <header className="appTitlebar" aria-label="CC Frontstage 标题栏" data-active={frame.active}
        onPointerDown={e => {
          if (e.button !== 0 || e.pointerType !== "mouse" || !isCaption(e)) return;
          titlePointer.current = { id: e.pointerId, x: e.screenX, y: e.screenY };
          e.currentTarget.setPointerCapture(e.pointerId);
        }} onPointerMove={e => {
          const p = titlePointer.current;
          if (!p || p.id !== e.pointerId || !(e.buttons & 1)) return;
          if (Math.max(Math.abs(e.screenX - p.x), Math.abs(e.screenY - p.y)) < 4) return;
          titlePointer.current = null;
          e.currentTarget.releasePointerCapture(e.pointerId);
          frameAction("drag");
        }} onLostPointerCapture={() => { titlePointer.current = null; }}
        onDoubleClick={e => { if (isCaption(e)) frameAction("toggle"); }}>
        <div className="appTitlebarBrand" title="CC Frontstage"><Mark small /> <strong>CC Frontstage</strong></div>
        {headerControls}
        <div className="captionKeyboard" aria-label="窗口控件">
          <button onClick={() => frameAction("minimize")}>最小化窗口</button>
          <button onClick={() => frameAction("toggle")}>{frame.maximized ? "还原窗口" : "最大化窗口"}</button>
          <button onClick={() => frameAction("close")}>关闭窗口</button>
        </div>
      </header>}
      {mobile && (
        <button
          className="sideShade"
          aria-label="收起侧栏"
          onClick={() => MB(false)}
        />
      )}
      <aside aria-label="工作台侧栏" className={cx("side inkSidebar", sidebarCss.root, mobile && "show")}>
        {!inDesktop && <div className="brand">
          <Mark />
          <div>
            <strong>CC Frontstage</strong>
            <small>本地 CLI 工作台</small>
          </div>
        </div>}
        <nav className="inkPrimary" aria-label="工作台导航">
        <button
          className={cx("newchat", sidebarCss.newSession)}
          disabled={posting || !sidebar}
          title={`在「${projectName}」中新建对话`}
          onClick={() => newChatIn(thisProject?.listed === 0 ? null : project)}
        >
          <span>
            <PenLine size={16} />
            新建对话
          </span>
          <kbd aria-hidden="true">Ctrl Alt N</kbd>
        </button>
        <button className="inkNavItem" title="选择项目文件夹" aria-label="选择项目文件夹" onClick={openProjects} disabled={posting || !sidebar}><FolderPlus size={16}/>添加项目文件夹</button>
        <button className="inkNavItem" aria-label="仅查看归档会话" aria-pressed={listView.archive === "only"} disabled={!sidebar} onClick={() => updateListView("archive", listView.archive === "only" ? "hide" : "only")}><Archive size={16}/>已归档</button>
        </nav>
        <div className="sideTools">
          <div className={cx(toolbarCss.sectionHeader, "dshToolbar")}>
            <span className={toolbarCss.sectionLabel}>{listView.archive === "only" ? "归档会话" : "会话"}</span>
            <div className="sideCommands">
            <button className="sideAddProject sideOpenLink" title="打开 CC Frontstage 链接 · Alt+L" aria-label="打开 CC Frontstage 链接" type="button" onClick={openLinkDialog} disabled={posting || !sidebar}>
              <Link2 size={15} aria-hidden="true" />
            </button>
            <button className="sideAddProject" type="button" aria-label="会话列表选项" title="会话列表选项" aria-haspopup="menu" aria-expanded={popup?.kind === "view"}
              onClick={e => popup?.kind === "view" ? closePopup(true) : setPopup(captureMenu(e, "view", "view", "会话列表选项", viewMenu(listView, updateListView)))}><SlidersHorizontal size={15} /></button>
            </div>
          </div>
          <div className="search">
            <label htmlFor="sidebar-query" className="searchIcon"><Search size={15} aria-hidden="true" /></label>
            <input
              id="sidebar-query"
              ref={searchInput}
              placeholder="搜索对话或项目"
              value={query}
              onChange={(e) => Q(e.target.value)}
              aria-label="搜索对话"
            />
            {!query && <kbd aria-hidden="true">Ctrl K</kbd>}
            {query && <button type="button" className="searchClear" aria-label="清空搜索" onClick={() => { Q(""); searchInput.current?.focus(); }}><X size={13} /></button>}
          </div>
        </div>
        <WorkspaceSidebar
          projects={projects} chats={list} state={sidebar} pending={sidebarPending}
          query={query} snippets={snippets} searching={!!term && matched?.term !== term} view={listView} openId={cid} activeProject={project} runningIds={runningIds}
          posting={posting} onChange={changeSidebar} popup={popup} onSessionMenu={openChatMenu} onProjectMenu={openProjectMenu}
          onRename={chatActions.rename} onArchive={archiveChat} onReorder={reorder}
          onSelect={chat => { if (!busy.current) pick(chat.id, chat.project || null); }}
          onNew={newChatIn}
        />
        <QuotaCard api={api} Modal={Modal}/>
        <div className="sidefoot">
          <button
            onClick={() => {
              M("setup");
              MB(false);
            }}
          >
            <Settings2 size={16} />
            连接与设置
            <ChevronRight size={14} />
          </button>
          <div>
            <i /> 本机运行<span>{health?.appVersion ? `v${health.appVersion}` : ""}</span>
          </div>
        </div>
      </aside>
      {sideCollapsed && <div className="dshCollapsedRail" aria-label="快捷侧栏">
        {!inDesktop && <button type="button" className="icon" aria-label="展开会话侧栏" title="展开会话侧栏" onClick={toggleSidebar}><PanelLeft size={17} /></button>}
        <button type="button" className="icon" aria-label="快速新建对话" title="新建对话" onClick={() => newChatIn(thisProject?.listed === 0 ? null : project)} disabled={posting}><Plus size={18} /></button>
        <button type="button" className="icon" aria-label="快速搜索会话" title="搜索会话" onClick={() => { setSideCollapsed(false); requestAnimationFrame(() => searchInput.current?.focus()); }}><Search size={17} /></button>
        <button type="button" className="icon" aria-label="打开连接与设置" title="连接与设置" onClick={() => M("setup")}><Settings2 size={17} /></button>
      </div>}
      {!sideCollapsed && <div className="dshResize" role="separator" aria-label="调整会话侧栏宽度" aria-orientation="vertical" tabIndex={0} onPointerDown={moveSidebar} onPointerMove={e => {
        if (e.currentTarget.hasPointerCapture(e.pointerId)) setSideWidth(Math.min(410, Math.max(210, Math.round(e.clientX))));
      }} onKeyDown={e => { if (e.key === "ArrowLeft" || e.key === "ArrowRight") { e.preventDefault(); setSideWidth(w => Math.min(410, Math.max(210, w + (e.key === "ArrowLeft" ? -12 : 12)))); } }} />}
      <main className="main">
        {(!inDesktop || cid && detail) && <header className={inDesktop ? "appViewTabs" : undefined}>
          {!inDesktop && headerControls}
          {cid && detail && <SessionTabs view={sessionView} setView={setView} />}
        </header>}
        <div className={cx("dshConversationBody", !cid && "dshBlankBody")}>
        <div className="content" inert={detailsMode === "full" || undefined}>
          {!!trail.length && <div className="refNav" role="navigation" aria-label="引用导航"><span><Link2 size={15}/> {anchor ? "正在查看引用原文" : "已打开链接中的会话"}</span><button type="button" disabled={posting} onClick={() => visitRef(trail.at(-1), null, true)}><Undo2 size={14}/> 返回引用处</button></div>}
          {cid && !detail ? (
            <div className="loading">
              <LoaderCircle className="spin" />
              正在读取对话…
            </div>
          ) : cid && detail ? (
            <Transcript key={cid} receipts={receipts} detail={detail} notify={notify} titles={titles} anchor={anchor} onOpenRef={openRef} onCopyRef={copyRef} Mark={Mark}
              jump={jump} onLocated={locate} view={sessionView} setView={setView} onFork={forkAt} allowFork={conversationMode === "print" && !!health?.fork} onOutput={outputAction} onOutputMenu={outputContext} />
          ) : (
            <Welcome
              health={health}
              setup={() => M("setup")}
              choose={(text) => {
                updateText(text);
                input.current?.focus();
              }}
            />
          )}
          {detail?.archived && <div className="dshArchiveNotice"><Archive size={16} /><span>已归档 · 发送消息时恢复</span><button type="button" className="quiet" onClick={() => archiveChat(detail, false)}>恢复会话</button></div>}
          {detail?.nativeReady && (!detail.lastRoute || detail.lastRoute !== health?.routeId) && <div className="attachmentHint" role="note">当前连接与该会话上次记录不同（或无旧记录）；继续将由「{health?.route || "当前 Claude Code 配置"}」处理历史上下文。</div>}
          <div className="composewrap slashAnchor">
            {slash.menu}
            <div
              className={cx("composer", inputCss.card, terminalBusy && "composerTerminal", drag && "drag")}
              onDragOver={(e) => {
                if (!Array.from(e.dataTransfer.types).includes("Files")) return;
                e.preventDefault();
                e.dataTransfer.dropEffect = active ? "none" : "copy";
                DR(!active);
              }}
              onDragLeave={() => DR(false)}
              onDrop={(e) => {
                if (!Array.from(e.dataTransfer.types).includes("Files")) return;
                e.preventDefault();
                DR(false);
                if (!active) {
                  if (Array.from(e.dataTransfer.items || []).some(item => item.webkitGetAsEntry?.()?.isDirectory)) {
                    notify("请拖入单个文件，不支持文件夹。");
                  } else addFiles(e.dataTransfer.files);
                }
              }}
            >
              {!!refs.length && <section className="draftRefs" aria-label="本轮内部引用">
                <small>{nativeConversation || printWorking ? "此通道将正文原样送给 Claude；需要引用内容时请先粘贴到正文。" : "发送链接时会附上标题、本机路径和会话编号（见发送回执）；默认不附上原文"}</small>
                {refs.map(r => <div className="draftRef" key={r.uri}>
                  <span title={titles.get(r.cid)}><Link2 size={13}/> {r.mid ? `${++quoteNumber}. ` : "会话 · "}{titles.get(r.cid) || (r.mid ? "本机消息" : "本机会话")}</span>
                  <button type="button" disabled={posting} onClick={() => openRef(r)}>{r.mid ? "定位原文" : "打开会话"}</button>
                  {r.mid && (draft.quotes[r.uri] ? <button type="button" disabled={posting} onClick={() => { const next = { ...draft.quotes }; delete next[r.uri]; patch({ quotes: next }); }}>取消附文（{draft.quotes[r.uri].end-draft.quotes[r.uri].start} 字）</button> :
                    !nativeConversation && !printWorking && <button type="button" disabled={posting} onClick={() => previewRef(r)}>预览并附上原文</button>)}
                </div>)}
              </section>}
              {draft.files.length > 0 && (
                <div className="chips" data-image-gallery>
                  {draft.files.map((f, i) => {
                    const image = draftImage(f);
                    return <span key={i} className={image ? "draftImageChip" : undefined}>
                      {image ? <ImageThumb image={image}/> : <><FileText size={13} /><b title={f.name}>{f.name}</b></>}
                      <button
                        disabled={readingFiles} aria-label={"移除 " + f.name}
                        onClick={() =>
                          patch({
                            files: draft.files.filter((_, j) => i !== j),
                          })
                        }
                      >
                        <X size={12} />
                      </button>
                    </span>;
                  })}
                </div>
              )}
              {!!draft.files.length && nativeConversation && <div className="attachmentHint" id="attachment-hint">
                附件会以原生 @ 路径附在正文中。需要时可请 Claude 读取附件。
              </div>}
              {draft.files.length > 0 && !nativeConversation && <p className="attachmentHint" id="attachment-hint">
                {draft.text.trim() ? "所选材料将随本轮消息发送。" : "请先输入消息；附件不会单独发送。"}
              </p>}
              <textarea
                ref={input}
                rows={1}
                aria-label="消息"
                {...slash.textarea}
                aria-describedby={[draft.files.length ? "attachment-hint" : "", commandHint ? "slash-command-hint" : ""].filter(Boolean).join(" ") || undefined}
                disabled={composerRestoring}
                placeholder={composerRestoring ? "正在恢复会话…" : "输入消息，或键入 / 查看命令…"}
                value={draft.text}
                onChange={(e) => slash.change(e.currentTarget)}
                onPaste={pasteComposer}
                onKeyDown={(e) => {
                  if (e.nativeEvent.isTrusted && !e.repeat && !e.isComposing && !e.altKey && ((e.ctrlKey || e.metaKey) && e.code === "KeyV" || e.shiftKey && e.key === "Insert")) {
                    filePasteFallback();
                  }
                  if (e.isComposing || e.nativeEvent.isComposing || e.keyCode === 229 || slash.keyDown(e)) return;
                  if (e.key === "Enter" && !e.shiftKey) {
                    e.preventDefault();
                    send();
                  }
                }}
              />
              {commandHint && <div className="attachmentHint slashHint" id="slash-command-hint">
                <span>{commandHint}</span>
                {indentedSkill && <button type="button" className="slashLiteral" disabled={!canEditSlash}
                  onClick={() => send("literal")}>按原文发送</button>}
              </div>}
              <ComposerTools model={draft.model} modelNames={modelNames}
                modelTitle={terminalBusy ? `工具栏只修改当前会话。手动输入时，${nativeModelNotice}当前：${modelNames[draft.model]}` : undefined}
                effort={draft.effort} efforts={Object.fromEntries(["auto", ...(health?.efforts || [])].map(k => [k, effortNames[k] || k]))}
                access={access} accessNames={accessName} accessChoices={permissionModes} legacyAccess={legacyPermissions}
                accessTitle={accessOptions[access]?.[1] || "遵循原生 Claude Code 权限模式。"} firstFullAccess={!fullConfirmed}
                edit={editOption} fileInput={attach} files={addFiles} reading={readingFiles} restoring={composerRestoring}
                add={{ title: "可选择、拖入或粘贴图片和文件；" + attachmentLimitLabel, click: () => attach.current?.click() }}
                pasteAvailable={health?.fileClipboard} paste={() => addFiles(null, true, true)} posting={posting}
                showStop={printGenerating || terminalRunning} stopping={stopping} stop={stop}
                sending={posting || readingFiles || composerRestoring || (!draft.text.trim() && !(nativeConversation && draft.files.length))}
                send={() => send(indentedSkill ? "skill" : null)} terminalReady={terminalBusy ? !!terminalPromptReady : undefined}
                sendName={terminalBusy ? "发送到原生终端" : printWorking ? "发送" : indentedSkill ? "执行 Skill" : slash.intent?.entry ? "执行命令" : "发送"}
                sendLabel={terminalBusy ? "发送至终端" : printWorking ? "发送" : indentedSkill ? "执行 Skill" : slash.intent?.entry ? "执行" : "发送"} />
            </div>
            {nativeTerminal?.pendingOptions ? <div className="composerOptionNote" role="status">本轮结束后生效，终端空闲时会自动重连。</div> :
              (active || terminalBusy) && optionNotes[cid]?.text && <div className="composerOptionNote" role="status">{optionNotes[cid].text}</div>}
            {background.length > 0 && <details className="backgroundStatus">
              <summary>后台任务 {background.length} 项运行中</summary>
              {background.map(t => <div key={t.id}><span>{t.label}</span><button type="button" className="quiet" onClick={() => stopTask(t.id)} aria-label={`停止后台任务：${t.label}`}>停止此任务</button></div>)}
              {currentRun?.note && <small role="status">{currentRun.note}</small>}
            </details>}
            {!!nativeTerminal?.background && <button type="button" className="backgroundStatus quiet" title="在原生终端打开 /tasks，可单独停止任务"
              disabled={posting} onClick={() => !busy.current && sendToTerminal("/tasks")}>后台任务 {nativeTerminal.background} 项运行中 · 管理</button>}
            {terminalWaiting && <button type="button" className="questionTerminalHint" onClick={() => revealTerminal()}>终端在等你确认 · 去原生终端处理</button>}
            {pendingTerminalTurn && (terminalWaiting || pendingTerminalTurn.restart) && <div className="composerOptionNote" role="status">
              {pendingTerminalTurn.restart ? "终端重连后发送这条消息。" : "终端就绪后发送这条消息。"} <button type="button" className="quiet" onClick={() => saveTerminalTurn(cid, null)}>取消待发送</button>
            </div>}
            {!!runIndex?.codexPending?.[cid] && <button type="button" className="backgroundStatus quiet" onClick={revealCodex}>Codex 有 {runIndex.codexPending[cid]} 条新回报 · 查看</button>}
            <div className="composerfoot compactFoot">
              {detail?.id === cid && !!detail?.messages?.length && <Metrics key={`${cid}:${draft.model}:${health?.routeId}:${terminalBusy}`}
                detail={detail} selection={terminalBusy ? null : draft.model} selectedLabel={terminalBusy ? "原生终端" : modelNames[draft.model]}
                resolvedModel={!terminalBusy && modelRows?.key === modelKey ? modelRows.rows[draft.model] : null}
                contextChannel={terminalBusy ? "terminal" : active ? "print" : null}
                canRead={!terminalBusy && !active && health?.cli && detail.nativeReady} readContext={() => api(`chats/${cid}/context-usage`, "POST", {model:draft.model})}/>}
              <div className="routeIndicator">
                {terminalBusy ? <button type="button" className="routeHint" onClick={() => revealTerminal()} aria-label="查看原生终端"
                  title={nativeTerminal?.sessionChanged ? "原生终端已切换会话" : "通过原生终端 · 点击查看"}><ShieldCheck size={13}/><span>{nativeTerminal?.sessionChanged ? "原生终端已切换会话" : "通过原生终端 · 点击查看"}</span></button> : otherRuns.length > 0 ? (
                  <button className="jumpActive" title={`${otherRuns.length} 个其他会话在运行 · 查看`} aria-label={`${otherRuns.length} 个其他会话在运行 · 查看`} onClick={jumpToActive}>
                    <Layers size={13}/><span>{otherRuns.length} 个其他会话在运行 · 查看</span>
                  </button>
                ) : (
                  <button className="routeHint" onClick={() => M("setup")} title={health?.route || "查看连接"} aria-label="查看当前 CLI 连接"><ShieldCheck size={13}/><span>Claude Code · {health?.cli ? health.route || "使用 CLI 配置" : "连接待设置"}</span></button>
                )}
              </div>
              <div className="footActions">
                <button type="button" className="slashTrigger" aria-label="斜杠命令" title="输入 / 查看命令"
                  aria-haspopup="listbox" aria-expanded={slash.open} aria-controls={slash.open ? slash.listId : undefined}
                  onMouseDown={e => e.preventDefault()} onClick={slash.show} disabled={!canEditSlash}>/<span> 命令</span></button>
                <span className="composerKeys">Enter 发送 · Shift + Enter 换行</span>
              </div>
            </div>
          </div>
        </div>
        {detailsMode && detail && <>
          {detailsMode !== "full" && <div className="dshDetailsResize" role="separator" aria-label="调整右侧面板宽度" title="拖动调整右侧面板宽度，双击恢复默认"
            aria-orientation="vertical" tabIndex={0} onPointerDown={resizeDetails} onPointerMove={resizeDetails}
            onPointerUp={resizeDetails} onPointerCancel={resizeDetails} onDoubleClick={() => persistDetailsWidth(0)} onKeyDown={resizeDetailsKeys}/>}
          <SessionDetails codex={<CodexPanel key={cid} receipts={receipts} cid={cid} api={api} notify={notify} Dialog={Modal}
              detail={detail} titles={titles} onOpenRef={openRef} onOutput={outputAction} onOutputMenu={outputContext}/>} copyResume={async command => { try { await navigator.clipboard.writeText(command); notify("已复制 PowerShell 续聊命令。"); } catch (e) { notify(e.message); } }}
            terminal={<NativeTerminal api={api} detail={detail} health={health} options={{ model: draft.model, effort: draft.effort }} beforeStart={() => optionWrites.current.get(cid)}
              status={nativeTerminal} changed={()=>Promise.allSettled([healthRefresh(),load(detail.id),listRefresh()])}/>}
            key={cid} detail={detail} width={detailsWidth} tab={detailsTab} setTab={showDetailsTab}
            onOutput={outputAction} onOutputMenu={outputContext} full={detailsMode === "full"} setFull={full => showDetails(full ? "full" : "open")}
            close={() => showDetails("")} copy={() => copyRef(sessionUri(cid))} show={showProject} archive={() => archiveChat(detail, false)} go={locate} />
        </>}
        </div>
      </main>
      <PopupMenu menu={popup} close={closePopup} />
      {modal === "copyRef" && manualLink && (
        <Modal title={manualLink.identity ? "复制会话 ID" : manualLink.isSession ? "复制会话链接" : "复制消息链接"} close={() => M("")}>
          <p className="desc">浏览器未允许写入剪贴板。{manualLink.identity ? (manualLink.native ? "请手动复制原生 Claude Code Session ID。" : "请手动复制 CC Frontstage 会话 ID。") : "请手动复制下方链接，在 CC Frontstage 内打开。"}</p>
          <input className="manualRef" aria-label={manualLink.identity ? "会话 ID" : manualLink.isSession ? "内部会话链接" : "内部消息链接"} autoFocus readOnly value={manualLink.uri} onFocus={e => e.target.select()} />
        </Modal>
      )}
      {modal === "openLink" && <OpenLinkDialog
        open={target => openRef(target, anchor?.mid, () => M(""))}
        close={() => { ++navEpoch.current; M(""); }}
      />}
      {modal === "quoteRef" && preview && <Modal title="预览引用原文" close={() => { setPreview(null); M(""); }}><QuotePreview key={preview.uri} source={preview} canAdd={!!health?.cli} routeName={preview.routeName} close={() => { setPreview(null); M(""); }} accept={acceptQuote}/></Modal>}
      {modal === "projects" && (
        <Modal
          title="项目文件夹"
          eyebrow="PROJECTS"
          close={() => {
            if (!picking) M("");
          }}
        >
          <p className="desc">
            Claude Code 会在所选目录启动，工具访问由原生权限档位处理。已有对话始终属于原项目。
          </p>
          <div className="projectList" aria-label="项目列表">
            {[
              {
                id: null,
                name: "普通对话",
                path: "使用工作台的默认会话目录",
              },
              ...projects,
            ].map((x) => (
              <button
                key={x.id || "personal"}
                className={x.id === project ? "current" : ""}
                disabled={picking}
                onClick={() => selectProject(x.id)}
              >
                <FolderOpen size={16} />
                <span>
                  <strong>{x.name}</strong>
                  <small>{x.path}</small>
                </span>
                {x.id === project && <Check size={15} />}
              </button>
            ))}
          </div>
          <button
            className="primary browseProject"
            disabled={picking}
            onClick={() => addProject(true)}
          >
            <FolderOpen size={15} />
            {picking ? "正在打开…" : "浏览本机文件夹…"}
          </button>
          <form
            className="projectForm"
            onSubmit={(e) => {
              e.preventDefault();
              addProject(false);
            }}
          >
            <label className="fieldlabel">
              或粘贴文件夹完整路径
              <input
                aria-label="项目文件夹完整路径"
                placeholder="从资源管理器地址栏复制路径"
                value={projectPath}
                disabled={picking}
                onChange={(e) => PP(e.target.value)}
              />
            </label>
            <button className="quiet" disabled={picking || !projectPath.trim()}>
              使用此目录
            </button>
          </form>
          {projectError && (
            <p role="alert" className="notebox warn">
              {projectError}
            </p>
          )}
          <p className="projectHint">
            添加项目不会上传整目录。仅选你信任且可交给服务商处理的资料目录。
          </p>
        </Modal>
      )}
      {modal === "setup" && (
        <Modal title="连接与设置" reserveFeedback eyebrow="CONNECTION" close={() => M("")}>
          <p className="desc">
            沿用本机 Claude Code 的配置。这里不需要填写
            Key，检查连接也不会消耗额度。
          </p>
          <div className="checkrow">
            <span>原版 Claude Code</span>
            <b>{health?.cli ? "v" + health.version : "未就绪"}</b>
          </div>
          <div className="checkrow">
            <span>当前路由</span>
            <b>{health?.route || "检测中"}</b>
          </div>
          <label className="checkrow prefRow">
            <span>对话方式</span>
            <select value={conversationMode} disabled={prefSaving} onChange={async e => {
              const value = e.target.value;
              PF(true);
              try { setConversationMode((await api("preferences", "PATCH", { conversationMode: value })).conversationMode); }
              catch (err) { notify(err.message); }
              finally { PF(false); }
            }}>
              <option value="terminal">原生终端（默认）</option><option value="print">直接调用</option>
            </select>
          </label>
          <p className="desc">已连接的会话沿用当前进程，结束连接后按新设置启动。对话分叉和编辑重发使用直接调用。</p>
          <CodexReleaseSetting api={api} notify={notify}/>
          <div className={"notePanel " + (health?.ready ? "good" : "")}>
            <ShieldCheck size={18} />
            <span>
              {health?.cli
                ? health.note
                : health?.version || "正在检查本机配置。"}
            </span>
          </div>
          <label className="checkrow prefRow">
            <span>新对话默认思考深度</span>
            <select
              aria-label="新对话默认思考深度"
              value={baseEffort}
              disabled={prefSaving}
              onChange={async (e) => {
                const val = e.target.value;
                PF(true);
                try {
                  const pref = await api("preferences", "PATCH", {
                    defaultEffort: val,
                  });
                  BE(pref.defaultEffort);
                  notify("已保存为新对话的默认深度");
                } catch (err) {
                  notify(err.message);
                } finally {
                  PF(false);
                }
              }}
            >
              {["auto", ...(health?.efforts || [])].map((k) => (
                <option key={k} value={k}>
                  {effortNames[k]}
                </option>
              ))}
            </select>
          </label>
          {health?.desktop && <>
            <section className="desktopSettings" aria-label="桌面窗口">
              <label className="checkrow"><span><b>关闭窗口时驻留通知区</b><small>最小化保留任务栏按钮；关窗驻留不会中断生成。</small></span>
                <input type="checkbox" aria-label="关闭窗口时驻留通知区" checked={desktopPrefs?.closeToTray ?? true} disabled={!desktopPrefs || desktopSaving}
                  onChange={e => saveDesktopPreference("closeToTray", e.target.checked)}/></label>
              <small>{desktopPrefs && !desktopPrefs.tray ? "通知区图标不可用，关闭窗口将改为询问退出。" : "单击通知区 CC Frontstage 图标恢复；右键可新建、搜索、设置或退出。"}</small>
              <small>{desktopPrefs && !desktopPrefs.tasks ? "系统未启用任务栏快捷任务，仍可使用通知区菜单。" : "右键任务栏中的 CC Frontstage 图标可固定应用或使用快捷任务。"}</small>
            </section>
            <section className="desktopSettings" aria-label="任务结束通知">
              <label className="checkrow"><span><b>任务结束提示音</b><small>任务完成或失败时播放 Windows 系统提示音。</small></span>
                <input type="checkbox" aria-label="任务结束提示音" checked={desktopPrefs?.completionSound ?? false} disabled={!desktopPrefs || desktopSaving}
                  onChange={e => saveDesktopPreference("completionSound", e.target.checked)}/></label>
              <label className="checkrow"><span><b>任务栏数字角标</b><small>离开窗口时累加；回到窗口自动清零。驻留通知区时显示在托盘图标上。</small></span>
                <input type="checkbox" aria-label="任务栏数字角标" checked={desktopPrefs?.completionBadge ?? false} disabled={!desktopPrefs || desktopSaving}
                  onChange={e => saveDesktopPreference("completionBadge", e.target.checked)}/></label>
            </section>
          </>}
          <section ref={updateSection} className="updateBox" aria-label="软件更新">
            <div className="updateRow"><div><b>软件更新</b><small>当前 v{health?.appVersion || "…"} · Windows 稳定版</small></div><button className="quiet" disabled={!!updateBusy} onClick={checkRelease}><RefreshCw size={14} className={updateBusy === "check" ? "spin" : ""}/>{updateBusy === "check" ? "正在检查" : "检查更新"}</button></div>
            <p>从公开的 GitHub 发布下载并验证签名，不需要 GitHub 登录、GitHub CLI 或模型 Key。网络不通时可手动下载便携包。</p>
            <p><a className="localnotice" href="https://github.com/liuniang3/cc-frontstage/releases/latest" target="_blank" rel="noreferrer noopener">在浏览器查看发布页 ↗</a></p>
            {(updateNote || health?.lastUpdate) && <p className="updateNote" aria-live="polite">{updateNote || health.lastUpdate}</p>}
            {release?.available && (release.installable ? <button className="launchSwitch" disabled={!!updateBusy || hasActivity} onClick={() => M("confirmUpdate")}><Download size={15}/>下载并安装 v{release.latest}</button> : <p>源码运行不支持原位安装，请下载便携版。</p>)}
          </section>
          <h3>如何连接</h3>
          <ol className="steps"><li>先让原版 Claude Code 能正常对话：请使用自己的 API Key 或受支持云平台；订阅登录仅在未修改的官方 CLI 内完成。CC Frontstage 不提供 Claude.ai 登录，也不代收或路由个人订阅凭证。</li><li>若使用 CC Switch，在它的 Claude 页选择你想用的配置、关闭自动故障转移，再回到这里点「重新检测」。使用官方或直连接入时不需要 CC Switch。</li></ol>
          {health?.ccSwitch && (
            <button
              className="launchSwitch"
              onClick={async () => {
                try {
                  await api("open-switch", "POST", {});
                  notify(
                    `已请求打开 CC Switch；请在 Claude 页自行确认所用配置。`,
                  );
                } catch (e) {
                  notify(e.message);
                }
              }}
            >
              <FolderOpen size={15} />
              打开 CC Switch
              <ArrowUpRight size={13} />
            </button>
          )}
          <p className="guideLinks">
            <a
              href="https://code.claude.com/docs/en/quickstart"
              target="_blank"
              rel="noreferrer noopener"
            >
              官方 CLI 安装说明 ↗
            </a>
            <a
              href="https://github.com/farion1231/cc-switch"
              target="_blank"
              rel="noreferrer noopener"
            >
              CC Switch 项目 ↗
            </a>
          </p>
          <details className="appAbout">
            <summary>关于 CC Frontstage</summary>
            <div><img src="/frontstage.png" alt="" width="48" height="48"/><p><b>CC Frontstage</b> · v{health?.appVersion}<br/>非官方第三方工具，与 Anthropic 无关联。名称中的 CC 指 Claude Code；请自行安装官方 Claude Code CLI。</p></div>
          </details>
          {health?.profileFallback && <p className="desc">旧数据仍在使用；本次未迁移。下次启动会重新尝试。</p>}
          <details>
            <summary>支持的材料与隐私</summary>
            <p>
              图片、PDF 和文件可拖入或粘贴；本机附件上传合计上限为 32 MiB，更大的文件可用路径交给 CLI。附件仅在你输入并发送消息后随本轮进入 CLI。不要添加密钥或机密材料。
            </p>
            <p>
              默认使用 CLI 手动审批，沿用用户、项目及组织的原生规则。请只打开可信项目，并在输入框下方检查当前权限。历史保存在本机；删除工作台记录不会删除 Claude Code
              自己的会话文件。工作台不保存供应商密钥，也不会替你切换账号。
            </p>
            <a
              className="localnotice"
              href="/notices.txt"
              onClick={async e => { if (!health?.desktop) return; e.preventDefault(); try { const res = await fetch("/notices.txt"); if (!res.ok) throw Error(); setNoticeText(await res.text()); M("notices"); } catch { notify("无法读取本地许可证。"); } }}
              target="_blank"
              rel="noreferrer noopener"
            >
              开源组件与许可证
            </a>
          </details>
          <div className="modalactions">
            <button className="quiet" onClick={requestQuit}>
              <Power size={14} />
              退出工作台
            </button>
            <button className="primary" onClick={recheck} disabled={checking}>
              <RefreshCw size={15} className={checking ? "spin" : ""} />
              {checking ? "检测中" : "重新检测"}
            </button>
          </div>
        </Modal>
      )}
      {modal === "openFile" && task && <Modal title="用 Windows 默认程序打开？" close={() => M("")}>
        <p className="desc">{task.file.name}。此类文件可能运行程序或脚本，请仅打开你信任的文件。确认将记住此扩展名。</p>
        <div className="modalactions"><button className="quiet" onClick={() => M("")}>取消</button><button className="primary" onClick={() => { M(""); outputAction(task.chat, task.mid, task.file, "open", true); }}>确认打开</button></div>
      </Modal>}
      {modal === "confirmUpdate" && release && (
        <Modal title="安装并重启工作台？" close={() => { if (!updateBusy) M("setup"); }}>
          <p className="desc">从 v{health?.appVersion} 升级到 v{release.latest}。工作台会校验签名和文件，再替换本目录的程序。项目、已保存的对话和设置会保留；未发送草稿不会恢复。请先退出其他运行中的 CC Frontstage 实例。</p>
          {updateNote && <p className="desc" aria-live="polite">{updateNote}</p>}
          <div className="modalactions"><button className="quiet" disabled={!!updateBusy} onClick={() => M("setup")}>取消</button><button className="primary" disabled={!!updateBusy} onClick={installRelease}>{updateBusy === "install" ? "正在校验安装…" : "确认安装并重启"}</button></div>
        </Modal>
      )}
      {(modal === "rename" || modal === "renameProject") && task && (
        <Modal title={modal === "rename" ? "重命名对话" : "重命名项目"} close={() => M("")}>
          <form onSubmit={e => {
            e.preventDefault(); action(async () => {
              if (modal === "rename") {
                await api(`chats/${task.id}`, "PATCH", { title: rename });
                await Promise.all([selected.current === task.id ? load(task.id) : null, listRefresh()]);
              } else {
                await api(`projects/${task.id}`, "PATCH", { name: rename });
                await Promise.all([projectRefresh(), listRefresh(), selected.current ? load(selected.current) : null]);
              }
            });
          }}>
            <label className="fieldlabel">{modal === "rename" ? "对话标题" : "项目名称"}<input autoFocus maxLength={60} value={rename} onChange={e => RN(e.target.value)} /></label>
            <div className="modalactions"><button type="button" className="quiet" onClick={() => M("")}>取消</button><button className="primary" disabled={!rename.trim()}>{modal === "rename" ? "保存标题" : "保存项目名称"}</button></div>
          </form>
        </Modal>
      )}
      {modal === "fork" && task && <Modal title="分叉这段会话？" close={() => M("")}>
        <p className="desc">会从{task.mid ? "选中的" : "最后一个"}已完成回合创建「{task.title}」的独立分支。现在不会请求模型；你发送新消息时，原版 Claude Code 才会用原连接续接该原生位置。</p>
        <div className="modalactions"><button className="quiet" onClick={() => M("")}>取消</button><button className="primary" onClick={() => action(async () => {
          const { id } = await api(`chats/${task.id}/fork`, "POST", task.mid ? { message: task.mid } : {});
          Q(""); if (listView.archive === "only") await updateListView("archive", "hide");
          await listRefresh(); pick(id, task.project || null); focusComposerSoon();
        })}><GitFork size={14}/> 创建分叉</button></div>
      </Modal>}
      {modal === "archiveActive" && task && <Modal title="停止并归档这段会话？" close={() => M("")}>
        <p className="desc">「{task.title}」仍有 CLI 工作。归档会停止这段会话的任务，已收到的回复会保留。</p>
        <div className="modalactions"><button className="quiet" onClick={() => M("")}>取消</button><button className="destructive" onClick={() => archiveChat(task, true, true)}>停止并归档</button></div>
      </Modal>}
      {modal === "removeProject" && task && <Modal title="从侧栏移除项目？" close={() => M("")}>
        <p className="desc">只移除「{task.name}」的项目登记，不删除文件夹和历史。已有会话仍绑定原目录，可从普通对话分组或原链接打开。重新添加同一目录可以恢复项目。</p>
        <div className="modalactions"><button className="quiet" onClick={() => M("")}>取消</button><button className="destructive" onClick={() => action(async () => {
          await api(`projects/${task.id}`, "DELETE", {});
          if (project === task.id && !selected.current) pick(null, null);
          await Promise.all([projectRefresh(), api("sidebar").then(setSidebar), selected.current ? load(selected.current) : null]);
        })}>移除项目登记</button></div>
      </Modal>}
      {modal === "delete" && task && <Modal title="删除这段本机记录？" close={() => M("")}>
        <p className="desc">「{task.title}」将从工作台移除，不可撤销。Claude Code 自己的原生记录不受影响。{(busyIds.has(task.id) || terminalActiveChats.includes(task.id)) && " 删除会停止此会话正在进行的工作，并关闭终端。"}</p>
        <div className="modalactions"><button className="quiet" onClick={() => M("")}>取消</button><button className="destructive" onClick={() => action(async () => {
          await api(`chats/${task.id}`, "DELETE", busyIds.has(task.id) || terminalActiveChats.includes(task.id) ? {stop:true} : {});
          const remaining = await listRefresh();
          if (selected.current === task.id) pick(remaining.find(c => !c.archived && (c.project || null) === project)?.id || null, project);
          W(old => Object.fromEntries(Object.entries(old).filter(([id]) => id !== task.id)));
          setSidebar(await api("sidebar"));
        })}>{busyIds.has(task.id) || terminalActiveChats.includes(task.id) ? "停止并删除" : "确认删除"}</button></div>
      </Modal>}
      {modal === "notices" && <Modal title="开源组件与许可证" close={() => M("setup")}><pre className="inkNotices">{noticeText}</pre></Modal>}
      {modal === "quit" && (
        <Modal title="退出本机工作台？" close={() => M("")}>
          <p className="desc">
            退出会停止正在运行的任务并关闭终端。已收到的回复会保留。
          </p>
          <div className="modalactions">
            <button className="quiet" onClick={() => M("")}>
              取消
            </button>
            <button
              className="primary"
              onClick={() =>
                action(async () => {
                  await api("quit", "POST", { stop: true });
                  SD(true);
                })
              }
            >
              停止任务并退出
            </button>
          </div>
        </Modal>
      )}
      {modal === "fullAccess" && fullRequest && <Modal title="启用完全访问权限？" eyebrow="CLAUDE CODE 权限" close={() => { setFullRequest(null); M(""); }}>
        <p className="desc">完全访问使用 Claude Code 原生 bypassPermissions。模型可使用原生 CLI 提供的工具读取、修改或删除本机文件，以及运行命令，不再逐次询问一般工具权限。并不只限于「{projectName}」文件夹。</p>
        <p className="desc">首次启用须确认，CC Frontstage 会记住这项确认。新会话默认手动审批；此会话的选项在当前窗口刷新时保留，不会提升 Windows 系统权限。</p>
        <div className="modalactions"><button className="quiet" onClick={() => { setFullRequest(null); M(""); }}>取消</button><button className="destructive" onClick={confirmAccess}>确认完全访问</button></div>
      </Modal>}
      {questionId ? <Modal key={questionId} className="questionDialog" closeOnBackdrop={false}
        title="Claude Code 有问题想确认" eyebrow="CLAUDE CODE · 提问" reserveFeedback close={deferApproval}>
        <NativeQuestions input={requestedApproval.input} respond={respondApproval} busy={!!approvalBusy}
          session={titles.get(requestedApproval.chat) || (requestedApproval.chat === cid ? title : "其他会话")}
          draft={questionDrafts[questionId]} saveDraft={draft => setQuestionDrafts(old => ({ ...old, [questionId]: draft }))}
          waiting={approvalQueue.length} defer={deferApproval}/>
      </Modal> : requestedApproval && <Modal key={requestedApproval.id} title="Claude Code 请求工具权限" eyebrow="PERMISSION REQUEST" reserveFeedback close={() => respondApproval("deny")}>
        <p className="desc">会话：{titles.get(requestedApproval.chat) || (requestedApproval.chat === cid ? title : "其他会话")} · 工具：<strong>{requestedApproval.tool}</strong></p>
        <p className="desc">请完整核对以下原生参数。仅允许此次不会修改 Claude Code 的长期授权；关闭弹窗会拒绝此次调用，CC Frontstage 不会替你同意。</p>
        <pre className="approvalInput" aria-label="工具调用参数">{requestedApproval.input}</pre>
        <div className="modalactions"><button className="quiet" disabled={!!approvalBusy} onClick={() => respondApproval("deny")} autoFocus>拒绝</button><button className="primary" disabled={!!approvalBusy} onClick={() => respondApproval("allow")}>仅允许此次</button></div>
        <div className="approvalQueueFooter">
          <small>{approvalQueue.length > 1 && `另有 ${approvalQueue.length - 1} 项待审批。`}</small>
          <button type="button" className="quiet" onClick={deferApproval} disabled={!!approvalBusy}>稍后处理</button>
        </div>
      </Modal>}
      {!modal && !requestedApproval && toast && (
        <div className="toast" role="status">
          {toast}
        </div>
      )}
    </div>
    </ModalFeedback.Provider>
  );
}
createRoot(document.getElementById("root")).render(<ImagePreviewProvider fetchImage={fetchPreview}><App /></ImagePreviewProvider>);
