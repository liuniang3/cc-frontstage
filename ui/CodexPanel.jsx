import React, { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { CodexTimeline } from './CodexTimeline.jsx';
import { replyActions } from './dsh/ReplyMarkdown.jsx';
import { Activity, ArrowUpRight, CircleDot, GitBranch, Link2, Plus, Radio, Send, Square, Unplug } from 'lucide-react';
import { NativeQuestions } from './NativeQuestions.jsx';
import './codex-panel.css';

const states = { idle:'空闲', running:'运行中', completed:'已完成', failed:'失败', waiting:'等待处理', interrupted:'已中断', stalled:'暂时无进展', unknown:'等待事件' };
const policies = { final:'仅完成 / 需要关注', manual:'仅手动', 'checkpoint:20m':'每 20 分钟检查点' };
const owners = { workbench:'工作台持有写入权', restoring:'正在恢复连接', releasing:'等待本轮结束并释放', desktop:'桌面会话 · 只读' };
const sandbox = { 'read-only':'只读', 'workspace-write':'项目内可写', 'danger-full-access':'完全访问' };
const approval = { 'untrusted':'未受信任的操作需审批', 'on-request':'按需审批', 'never':'不询问' };
const efforts = { minimal:'最低', low:'低', medium:'中', high:'高', xhigh:'超高', max:'最高' };
const decisions = { accept:'批准一次', acceptForSession:'在本会话批准', decline:'拒绝', cancel:'拒绝并中断' };
const actionStates = { confirm:'待用户确认', queued:'待处理', claimed:'等待 Codex 确认', failed:'未执行', unknown:'结果未知 · 不会自动重发' };
const fmt = v => Number.isFinite(v) ? v.toLocaleString() : '–';
const questionDrafts = new Map();
const deferredQuestions = new Set();
const composers = new Map();
const releasePath = 'codex/release-settings';

export function CodexReleaseSetting({ api, notify, offer, close }) {
  const [value, setValue] = useState(offer ? {recommended: 5} : null);
  const [saving, setSaving] = useState(false);
  const [note, setNote] = useState('');
  useEffect(() => {
    let live = true;
    api(releasePath).then(x => { if (live) setValue(x); })
      .catch(e => { if (live) setNote(e.message); });
    return () => { live = false; };
  }, [api]);
  async function change(action) {
    setSaving(true);
    try {
      setValue(await api(releasePath, 'POST', {action, confirm:true}));
      const message = action === 'enable' ? '配置已保存。请手动重启 Codex 桌面端后再尝试接管。' : '已恢复原设置，下次启动 Codex 桌面端时生效。';
      setNote(message);
      if (offer) { notify(message); close(); }
    } catch (e) { setNote(e.message); }
    finally { setSaving(false); }
  }
  return <div className={offer ? 'cxApproval' : 'cxSetup codexReleaseSetting'}>
    {!offer && <strong>让 Codex 桌面端更快释放会话</strong>}
    <p>启用后仅修改 <code>~/.codex/config.toml</code> 顶层的 <code>thread_unload_delay_secs</code> 为 {value?.recommended ?? 5} 秒，并备份原文件。请手动重启 Codex 桌面端后生效；工作台不会替你重启。</p>
    {!offer && value?.enabled && <small>配置已设为 {value.delay} 秒。</small>}
    {note && <p role="status">{note}</p>}
    <footer>
      {offer && <button type="button" className="quiet" onClick={close}>暂不设置</button>}
      {value?.managed ? <button type="button" className="quiet" disabled={saving} onClick={()=>change('undo')}>撤销释放设置</button> :
        value && !value.enabled && <button type="button" className={offer ? 'primary' : 'quiet'} disabled={saving} onClick={()=>change('enable')}>确认启用</button>}
    </footer>
  </div>;
}

export function CodexReport({body}) {
  return <details className="cxReport" open><summary><Radio size={15}/>Codex 回报</summary><div>{body.replace(/^【Codex 回报】\n?/,'')}</div></details>;
}

function Choice({ label, value = '', items, change, first = '跟随项目', disabled }) {
  const opts = { ...items };
  if (value && !(value in opts)) opts[value] = value;
  return <label>{label}<select aria-label={label} value={value} onChange={e => change(e.target.value)} disabled={disabled}>
    <option value="">{first}</option>{Object.entries(opts).map(([id, text]) => <option value={id} key={id}>{text}</option>)}
  </select></label>;
}

function Settings({ values, models, effectiveModel, set, busy, needsFull }) {
  const model = models.find(x => x.id === (values.model || effectiveModel));
  const effortNames = Object.fromEntries((model?.efforts?.length ? model.efforts : Object.keys(efforts)).map(e => [e, efforts[e] || e]));
  return <div className="cxSettings">
    <Choice label="Codex 模型" items={Object.fromEntries(models.map(x => [x.id, x.label]))} value={values.model} change={v => set('model', v)} disabled={busy}/>
    <Choice label="思考深度" items={effortNames} value={values.effort} change={v => set('effort', v)} disabled={busy}/>
    <Choice label="文件沙箱" items={sandbox} value={values.sandbox} change={v => v === 'danger-full-access' && needsFull ? needsFull() : set('sandbox', v)} disabled={busy}/>
    <Choice label="Codex 审批策略" items={approval} value={values.approval} change={v => set('approval', v)} disabled={busy}/>
    <Choice label="协作模式" items={{plan:'计划（可提出选项问题）'}} value={values.mode} change={v => set('mode', v)} first="正常" disabled={busy}/>
  </div>;
}

function ThreadStatus({link}) {
  const { last = {}, modelContextWindow: limit } = link.usage;
  const used = last.totalTokens;
  const percent = Number.isFinite(used) && limit > 0 ? 100 * used / limit : null;
  const title = link.title === link.id ? 'Codex 会话' : link.title;
  const model = [link.model || '模型未报告', efforts[link.effort] || link.effort].filter(Boolean).join(' · ');
  return <div className="cxStatus" data-state={link.state} role="group" aria-label="Codex 会话状态">
    <div><b role="status"><Activity size={14}/>{states[link.state] || link.state}</b>
      <strong title={link.title}>{title}</strong></div>
    <div className="cxRuntime"><span title={model}>{model}</span><small>{owners[link.ownership]}</small></div>
    <div className="cxUsage" title={`最近一次输入 ${fmt(last.inputTokens)} · 缓存 ${fmt(last.cachedInputTokens)} · 输出 ${fmt(last.outputTokens)}`}>
      <span>上下文{percent !== null && ` ${percent.toFixed(1)}%`}</span>
      {percent !== null && <meter aria-label="上下文占用" min="0" max={limit} value={used}/>}
      <span>{used == null && !limit ? '暂无数据' : `${fmt(used)} / ${fmt(limit)}`}</span>
    </div>
  </div>;
}

function RequestDialog({ request: q, link, Dialog, onReply, close, busy, error, waiting }) {
  const [draft, setDraft] = useState(() => questionDrafts.get(q.id));
  const input = useMemo(() => JSON.stringify({questions: (q.questions || []).map(r => ({...r, freeform: r.isOther || !r.options.length}))}), [q]);
  return <Dialog title={q.title} eyebrow="CODEX · 等待用户" close={close} closeOnBackdrop={false} className={q.kind === 'question' ? 'nativeQuestionDialog' : 'cxDialog'}>
    {q.kind === 'question' ? <NativeQuestions input={input} answerKey="id" respond={onReply} busy={busy} session={link?.title || 'Codex'} waiting={waiting}
      defer={close} draft={draft} saveDraft={d => {questionDrafts.set(q.id, d);setDraft(d)}}/>
      : <div className="cxApproval"><p>{link?.title || 'Codex'}</p>{q.reason && <p>{q.reason}</p>}{q.cwd && <code>{q.cwd}</code>}
        {q.command && <pre>{q.command}</pre>}{q.files?.map((f, i) => <code key={i}>{f.path}</code>)}
        <footer><button type="button" className="quiet" disabled={busy} onClick={close}>稍后处理</button>
          {q.decisions.map(d => <button type="button" className={d === 'accept' ? 'primary' : 'quiet'} key={d} disabled={busy} onClick={() => onReply(d)}>{decisions[d]}</button>)}
        </footer></div>}
    {error && <p className="cxAlert" role="alert">{error}</p>}
  </Dialog>;
}

export function ManagementLog({rows}) {
  if (!rows?.length) return null;
  const latest = rows.at(-1);
  const stamp = r => new Date(r.at * 1000).toLocaleString();
  return <details className="cxLog">
    <summary>Codex 管理记录 · {rows.length}<span>{stamp(latest)} · {latest.body}</span></summary>
    <ol>{[...rows].reverse().map(r => <li key={r.id}><time>{stamp(r)}</time> {r.body}
      {r.thread && <code>{r.thread}</code>}</li>)}</ol>
  </details>;
}

export function CodexPanel({cid, receipts, api, notify, Dialog, detail, titles, onOpenRef, onOutput, onOutputMenu}) {
  const links = useMemo(() => replyActions({ detail, titles, onOpenRef, onOutput, onOutputMenu }),
    [detail, titles, onOpenRef, onOutput, onOutputMenu]);
  const base = `chats/${cid}/codex/`;
  const [status, setStatus] = useState(null), [choice, select] = useState(''), [query, setQuery] = useState(''), [found, setFound] = useState(null), [target, setTarget] = useState(null);
  const [form, setForm] = useState(null), [models, setModels] = useState([]), [pendingId, setPendingId] = useState(''), [confirmation, setConfirmation] = useState(null);
  const [enableIntent, setEnableIntent] = useState(null);
  const [releaseOffer, setReleaseOffer] = useState(false);
  const [forceOffer, setForceOffer] = useState(null);
  const [busy, setBusy] = useState(''), [fault, setFault] = useState(''), [flash, refresh] = useState(0), [custom, setCustom] = useState(null);
  const [page, setPage] = useState({ tid:'', events:[], live:[] });
  const scroller = useRef(null), stick = useRef(true), submitting = useRef(false), known = useRef(new Set());
  const link = status?.links.find(r => r.id === choice) || status?.links.at(-1);
  const tid = link?.id || '';
  const activeTid = useRef(''); activeTid.current = tid;
  const enabled = enableIntent ?? status?.enabled;
  const moving = !!link?.turnId;
  const text = (page.tid && composers.get(page.tid)) || '';
  const [draft, setDraft] = useState('');
  const writable = link?.ownership === 'workbench';
  const get = (op, data, signal) => api(base + op, data ? 'POST' : 'GET', data || undefined, signal);

  useEffect(() => {
    const ctrl = new AbortController(); let timer;
    async function tick() {
      try {
        const x = await get('state', null, ctrl.signal);
        if (!ctrl.signal.aborted) setStatus(x);
      } catch (_) { /* the next read refreshes state */ }
      if (!ctrl.signal.aborted) timer = setTimeout(tick, moving ? 450 : 900);
    }
    tick(); return () => {ctrl.abort(); clearTimeout(timer)};
  }, [cid, moving, flash]);

  useEffect(() => {
    setDraft(composers.get(tid) || ''); setCustom(null); stick.current = true;
    setPage({tid, events:[], live:[]});
    if (!tid) return;
    const ctrl = new AbortController(); let timer, cursor = 0, events = [], livePreview = '';
    async function tick() {
      try {
        const r = await get('read', {thread:tid, since:cursor}, ctrl.signal);
        if (ctrl.signal.aborted) return;
        cursor = r.cursor;
        const preview = JSON.stringify(r.live);
        if (r.events.length) events = events.concat(r.events);
        if (!r.hasMore && (r.events.length || preview !== livePreview)) {
          livePreview = preview; setPage({tid, events, live:r.live});
        }
        timer = setTimeout(tick, r.hasMore ? 0 : r.live.length || r.events.length ? 250 : 700);
      } catch (_) { if (!ctrl.signal.aborted) timer = setTimeout(tick, 900); }
    }
    tick(); return () => {ctrl.abort(); clearTimeout(timer)};
  }, [tid]);

  const pageEvents = page.tid === tid ? page.events : [];
  const liveEvents = page.tid === tid ? page.live : [];
  const requests = status?.requests || [];
  useEffect(() => {
    if (!status) return;
    const now = new Set(status.requests.map(x => x.id));
    for (const id of known.current) if (!now.has(id)) {questionDrafts.delete(id); deferredQuestions.delete(id)}
    known.current = now;
    if (!pendingId || !now.has(pendingId)) setPendingId(status.requests.find(q => !q.sending && !deferredQuestions.has(q.id))?.id || '');
  }, [status, pendingId]);
  useLayoutEffect(() => {if (stick.current && scroller.current) scroller.current.scrollTop = scroller.current.scrollHeight}, [page, tid]);
  useEffect(() => {
    if (!status?.enabled || models.length) return;
    const ctrl = new AbortController();
    get('models', {}, ctrl.signal).then(r => {if (!ctrl.signal.aborted) setModels(r.models)}).catch(() => {});
    return () => ctrl.abort();
  }, [cid, status?.enabled]);

  async function act(op, data) {
    if (submitting.current) return;
    submitting.current = true; setBusy(op); setFault('');
    try {
      const r = await get(op, data);
      if (r.links) setStatus(r);
      if (r.models) setModels(r.models);
      return r;
    } catch (e) {setFault(e.message); notify(e.message);}
    finally {submitting.current = false; setBusy(''); refresh(n => n + 1);}
  }
  function saveDraft(value) {composers.set(tid, value); setDraft(value)}
  async function send(e) {
    e.preventDefault();
    if (!writable || !draft.trim() || busy) return;
    const value = draft;
    if (await act('send', {thread:tid, message:value})) {
      if (composers.get(tid) === value) {composers.delete(tid); if (activeTid.current===tid) setDraft('');}
      stick.current = true;
    }
  }
  function defer() {deferredQuestions.add(pendingId); setFault(''); setPendingId('')}
  const request = requests.find(x => x.id === pendingId && !x.sending);
  const requestLink = status?.links.find(x => x.id === request?.thread);
  const isTakingOver = link?.takeover && link.takeover !== 'timedout';
  function finishForce(op) {
    const {thread, token} = forceOffer;
    setForceOffer(null);
    return act(op, {thread, token});
  }
  const saveSettings = (k, v, confirm = false) => act('settings', {thread:tid, ...link.options, [k]:v, confirmFullAccess:confirm});
  if (!status) return <div className="cxPanel"><p>正在加载 Codex 工作区…</p></div>;
  return <section className="cxWorkspace" aria-label="Codex 工作区">
    {enabled && <div className="cxAuthority">
      <label className="cxToggle"><input type="checkbox" checked={!!status.permissions?.manage} disabled={!!busy}
        onChange={e=>act('permissions',{manage:e.target.checked,force:false})}/>允许 Claude 自主管理 Codex 会话</label>
      {status.permissions?.manage && <>
        <small>本聊天可直接新建、关联或取消关联，调整模型与模式，接管或交回桌面端。已确认完全访问时也可调整沙箱与审批策略。</small>
        <label className="cxToggle"><input type="checkbox" checked={status.permissions.force} disabled={!!busy}
          onChange={e=>act('permissions',{manage:true,force:e.target.checked})}/>允许 Claude 强制接管</label>
        <small className="cxAlert">强制接管会直接关闭整个 Codex 桌面端，中断所有桌面会话正在运行的任务，未发送的草稿可能丢失。</small>
      </>}
    </div>}
    {enabled && link && <ThreadStatus link={link}/>}
    <div className="cxPanel" ref={scroller} onScroll={e => {const x=e.currentTarget; stick.current=x.scrollHeight-x.clientHeight-x.scrollTop < 40}}>
      <header><div><small className="cxEyebrow">CLAUDE × CODEX</small><h3><GitBranch size={18}/> Codex 工作区</h3></div>
        <label className="cxToggle"><input type="checkbox" checked={enabled} disabled={busy==='enable'} onChange={async e => {const next=e.target.checked;setEnableIntent(next);await act('enable',{enabled:next});setEnableIntent(null)}}/> 启用协作</label>
      </header>
      {!enabled ? <p className="cxEmpty">开启后，Claude 可以委派给已授权的 Codex 会话。也可以在这里直接与 Codex 对话。</p> : <>
        <ManagementLog rows={receipts}/>
        <div className="cxConnection"><b><CircleDot size={13}/>{status.cli.running ? '官方 App Server' : 'Codex 未连接'} {status.cli.version}</b>
          {status.cli.path && <code title={status.cli.path}>{status.cli.path}</code>}
          {status.cli.problem && <p className="cxAlert" role="status">{status.cli.problem}</p>}
          {!status.cli.running && <button type="button" onClick={() => act('models', {})}>连接 Codex CLI</button>}
          {!status.desktopRunning && <button type="button" onClick={() => act('open', {})}>启动 Codex 桌面端</button>}
        </div>
        <div className="cxTools cxSessionbar"><button type="button" onClick={() => {setForm({title:'',project:status.project}); stick.current=false}}><Plus size={14}/>新建 Codex 会话</button>
          <button type="button" onClick={async () => {stick.current=false; const r=await act('list',{query:''}); if(r)setFound(r.threads)}}><Link2 size={14}/>关联桌面会话</button>
        </div>
        {form && <form className="cxForm" onSubmit={async e => {e.preventDefault();if(await act('create', {...form,title:form.title.trim() || 'Codex 会话'})){setForm(null);select('')}}}>
          <label>会话标题<input aria-label="Codex 会话标题" value={form.title} onChange={e => setForm({...form,title:e.target.value})} placeholder="Codex 会话"/></label>
          <label>项目文件夹<input aria-label="Codex 项目文件夹" required value={form.project} onChange={e => setForm({...form,project:e.target.value})}/></label>
          <Settings values={form} models={models} busy={!!busy} set={(k,v)=>setForm({...form,[k]:v})} needsFull={!status.fullAccessConfirmed ? ()=>setConfirmation('create') : null}/>
          <small>创建后允许当前 Claude 会话向它委派任务。</small>
          <div className="cxTools"><button className="cxPrimary" disabled={!!busy}>创建并授权</button><button type="button" onClick={()=>setForm(null)}>取消</button></div>
        </form>}
        {found && <div className="cxForm"><form className="cxTools" onSubmit={async e => {e.preventDefault(); const r=await act('list',{query});if(r)setFound(r.threads)}}>
          <input aria-label="Codex 会话链接或标题" placeholder="粘贴 codex:// 会话链接，或按标题搜索" value={query} onChange={e=>setQuery(e.target.value)}/>
          <button type="submit">查找</button><button type="button" onClick={()=>setTarget({id:query.trim()})} disabled={!query.trim()}>关联链接</button><button type="button" onClick={()=>{setFound(null);setTarget(null)}}>关闭</button></form>
          <div className="cxChoices">{found.filter(r=>!status.links.some(l=>l.id===r.id)).map(r=><button type="button" key={r.id} onClick={()=>setTarget(r)}>{r.title}</button>)}</div>
          {target && <div className="cxRequest"><b>{target.title || target.id}</b><p>默认只读。获取写入权后，Claude 才可向该会话发送任务。</p>
            <button type="button" onClick={async()=>{if(await act('link',{thread:target.id,title:target.title})){select(target.id.replace(/^codex:\/\/threads\//,''));setTarget(null);setFound(null)}}}>确认关联并授权</button><button type="button" onClick={()=>setTarget(null)}>取消</button>
          </div>}
        </div>}
        {status.actions.map(r=><div className="cxRequest" key={r.id}><b>{{create:'新建 Codex 会话',link:'关联请求',send:'委派给 Codex',interrupt:'中断请求'}[r.kind]}</b><small>{actionStates[r.state]}</small>
          {(r.args.title || r.args.message || r.thread) && <p>{r.args.title || r.args.message || r.thread}</p>}{r.args.project && <code>{r.args.project}</code>}{r.error && <p className="cxAlert">{r.error}</p>}
          {r.state==='confirm' && <button type="button" onClick={()=>act('action',{id:r.id,decision:'approve'})}>{r.kind==='link'?'确认关联并授权':'确认新建'}</button>}
          {r.state!=='claimed' && <button type="button" onClick={()=>act('action',{id:r.id,decision:'dismiss'})}>{r.state==='confirm'?'取消':'关闭'}</button>}
        </div>)}
        {requests.map(q=><button type="button" className="cxRequest cxAwaiting" key={q.id} disabled={!!q.sending} onClick={()=>{setFault('');setPendingId(q.id)}}>{q.title} · {status.links.find(r=>r.id===q.thread)?.title}</button>)}
        {status.unknown.map(x=><div className="cxRequest" key={x.id}><p>上次回报写入结果未知。</p><button onClick={()=>act('resolve',{id:x.id,delivered:true})}>已在 Claude 中看到</button><button onClick={()=>act('resolve',{id:x.id,delivered:false})}>未看到，允许重试</button></div>)}
        {!link ? <p className="cxEmpty"><Link2 size={17}/>新建会话，或关联一个已有的 Codex 会话。</p> : <>
          <label className="cxThreadSelect">Codex 会话<select aria-label="已关联的 Codex 会话" value={tid} onChange={e=>select(e.target.value)}>
            {['frontstage','desktop'].map(o=>status.links.some(r=>r.origin===o)&&<optgroup key={o} label={o==='frontstage'?'工作台创建':'桌面关联'}>{status.links.filter(r=>r.origin===o).map(r=><option value={r.id} key={r.id}>{r.title} · {states[r.state] || r.state}</option>)}</optgroup>)}
          </select></label>
          <div className="cxTools">
            {link.ownership==='desktop' ? <>{isTakingOver ? <button type="button" disabled={!!busy || link.takeover==='closing'} onClick={()=>act('canceltakeover',{thread:tid})}>取消等待</button> :
              <button type="button" disabled={!!busy} onClick={async()=>{const r=await act('takeover',{thread:tid});if(r?.offerReleaseSettings)setReleaseOffer(true)}}>{link.origin==='frontstage'?'尝试交还给 Claude':'接管写入'}</button>}
              {link.canForce && <button type="button" className="cxForce" disabled={!!busy} onClick={async()=>{const offer=await act('forceprepare',{thread:tid});if(offer)setForceOffer({...offer,thread:tid})}}>强制接管</button>}
              {!isTakingOver && <button type="button" onClick={()=>act('open',{thread:tid})}>在 Codex 中打开 <ArrowUpRight size={13}/></button>}</> :
              <button type="button" disabled={!!busy || link.ownership==='releasing'} onClick={()=>act('handoff',{thread:tid})}>在 Codex 中接手 <ArrowUpRight size={13}/></button>}
            {moving && <button type="button" onClick={()=>act('interrupt',{thread:tid})}><Square size={12}/>中断</button>}
          </div>
          {link.ownership==='desktop' && link.origin==='frontstage' && <small>已交给 Codex 桌面端，工作台只读跟踪。</small>}
          {isTakingOver && <p className="cxAlert" role="status">{{
            active:'Codex 桌面端正在运行或等待审批。结束或在桌面端停止后会自动接管。',
            releasing:'正在等待 Codex 桌面端释放… 请在桌面端切换到别的会话。',
            closing:'正在关闭 Codex 桌面端…',
            forced:'正在等待写入锁释放…',
          }[link.takeover]}</p>}
          {link.problem && <p className="cxAlert" role="status">{link.problem}</p>}
          {link.notice && <p role="status">{link.notice}</p>}
          {link.requiresFullAccess && <button type="button" onClick={()=>setConfirmation('project')}>确认项目的完全访问</button>}
          {link.ownership!=='desktop' && <details className="cxSetup"><summary>模型、思考与权限{link.settingsPending && ' · 下轮生效'}</summary>
            <Settings values={link.options} models={models} effectiveModel={link.model} busy={!!busy} set={saveSettings} needsFull={!status.fullAccessConfirmed ? ()=>setConfirmation('settings') : null}/>
          </details>}
          <div className="cxTools"><Choice label="关注策略" value={custom===null?link.policy:'custom'} items={{...policies,[link.policy]:policies[link.policy] || link.policy,custom:'自定义检查点或关键词…'}} first="选择策略" change={v=>v==='custom'?setCustom(link.policy):v&&act('watch',{thread:tid,policy:v})}/></div>
          {custom!==null && <form className="cxTools" onSubmit={async e=>{e.preventDefault();if(await act('watch',{thread:tid,policy:custom}))setCustom(null)}}><input value={custom} onChange={e=>setCustom(e.target.value)}/><button>应用</button><button type="button" onClick={()=>setCustom(null)}>取消</button></form>}
          <CodexTimeline key={tid} link={link} events={pageEvents} live={liveEvents} links={links}
            forward={seq => act('forward', {thread:tid, seq})} onBrowse={() => {stick.current = false}}/>
          <button type="button" className="cxUnlink" onClick={async()=>{if(await act('unlink',{thread:tid}))select('')}}><Unplug size={13}/>取消关联</button>
        </>}
      </>}
    </div>
    {status.enabled && tid && (writable || text || !!draft) && <form className="cxComposer" onSubmit={send}>
      <textarea aria-label="给 Codex 发消息" value={draft} onChange={e=>saveDraft(e.target.value)} rows={2} placeholder={writable?(moving?'补充要求，发送到当前 Codex 回合':'给 Codex 发消息…'):'只读 · 草稿已保留'}
        onKeyDown={e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.nativeEvent.isComposing&&e.keyCode!==229){e.preventDefault();send(e)}}}/>
      <button type="submit" aria-label="发送给 Codex" disabled={!draft.trim() || !!busy || !writable}><Send size={15}/></button>
    </form>}
    {request && Dialog && <RequestDialog key={request.id} request={request} link={requestLink} Dialog={Dialog} close={defer} busy={busy==='respond'} error={fault} waiting={requests.length}
      onReply={async (decision, answers)=>{if(await act('respond',{thread:request.thread,id:request.id,decision,answers})){deferredQuestions.add(request.id);setPendingId('')}}}/>}
    {forceOffer && Dialog && !request && <Dialog title="强制接管 Codex 会话？" eyebrow="CODEX · 接管写入" close={()=>finishForce('forcecancel')} closeOnBackdrop={false} className="cxDialog">
      <div className="cxApproval">
        {forceOffer.active && <strong className="cxAlert">当前会话正在运行或等待审批，强制接管会中断它。</strong>}
        <p>这会关闭整个 Codex 桌面端。所有桌面会话中正在运行的任务都会中断，待审批事项会作废，未发送的草稿可能丢失。</p>
        <p>工作台会尝试立即接管此会话。Codex 桌面端需要你手动重新打开。</p>
        <footer><button className="quiet" onClick={()=>finishForce('forcecancel')}>取消</button>
          <button className="danger" onClick={()=>finishForce('forceconfirm')}>关闭 Codex 并接管</button></footer>
      </div>
    </Dialog>}
    {releaseOffer && Dialog && !request && !forceOffer && <Dialog title="让 Codex 桌面端更快释放会话" eyebrow="CODEX · 接管写入" close={()=>setReleaseOffer(false)} closeOnBackdrop={false} className="cxDialog">
      <CodexReleaseSetting api={api} notify={notify} offer close={()=>setReleaseOffer(false)}/>
    </Dialog>}
    {confirmation && Dialog && !request && !forceOffer && <Dialog title="确认完全访问" eyebrow="CODEX · 权限" close={()=>setConfirmation(null)} closeOnBackdrop={false} className="cxDialog">
      <div className="cxApproval"><p>完全访问允许 Codex 在沙箱之外读写。只在你信任的项目中使用。</p><footer><button className="quiet" onClick={()=>setConfirmation(null)}>取消</button>
        <button className="primary" onClick={async()=>{const c=confirmation;setConfirmation(null);if(c==='settings'){await saveSettings('sandbox','danger-full-access',true)}else if(c==='create'){setForm({...form,sandbox:'danger-full-access',confirmFullAccess:true})}else{await act('confirmfull',{thread:tid,confirmFullAccess:true})}}}>确认完全访问</button></footer></div>
    </Dialog>}
  </section>;
}
