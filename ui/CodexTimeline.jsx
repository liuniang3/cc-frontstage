import React, { useEffect, useMemo, useState } from 'react';
import { ChevronRight, Send } from 'lucide-react';
import { ReplyMarkdown } from './dsh/ReplyMarkdown.jsx';

const stepStates = { completed:'完成', inProgress:'进行中', pending:'待处理' };
const pageSize = 8;
const endings = { turn_completed:'completed', turn_failed:'failed', turn_interrupted:'interrupted' };
const steps = new Set(['command', 'file_change', 'web_search', 'plan', 'reasoning_summary', 'diff']);
const rowKey = row => row.data?.item || row.key || row.seq;
const stamp = row => Date.parse(row?.ts) || row?.at * 1000;

// Keep native order and sequence numbers. A live item keeps its DOM identity when it settles.
function groupTurns(events, live) {
  const groups = [], byId = new Map();
  let current;
  for (const row of [...events, ...live]) {
    const { kind, turn } = row;
    if (kind === 'thread_ready') continue;
    const known = turn && byId.get(turn);
    if (known) current = known;
    else if (!current || current.end || (turn && current.id) || kind === 'turn_started') {
      current = { key: turn || rowKey(row), rows: [], steps: [], first: row };
      groups.push(current);
    }
    if (turn && !current.id) {
      current.id = turn;
      byId.set(turn, current);
    }
    if (row.live && (current.end || !row.text && ['commentary','final_answer'].includes(kind))) continue;
    if (row.live) current.live = true;
    if (kind === 'turn_started') { current.start = row; continue; }
    if (endings[kind]) current.end = row;
    if (kind === 'turn_completed') {
      if (row.text && !current.final) current.rows.push({...row, kind:'final_answer', title:'最终回复'});
    } else if (kind === 'turn_interrupted' && !row.text) continue;
    else if (kind === 'user_message' && !current.opening && !current.rows.length) current.opening = row;
    else if (steps.has(kind)) {
      current.steps.push(row);
      if (row.data?.steps?.length) current.plan = row.data.steps;
    } else {
      if (kind === 'final_answer') current.final = true;
      current.rows.push(row);
    }
  }
  return groups;
}

function duration(ms) {
  const seconds = Math.max(0, Math.floor(ms / 1000));
  if (seconds < 60) return `${Number((Math.max(ms, 0) / 1000).toFixed(1))} 秒`;
  return `${Math.floor(seconds / 60)} 分` + (seconds % 60 ? ` ${seconds % 60} 秒` : '钟');
}

function Progress({turn, state}) {
  const { end, plan, steps } = turn;
  const [now, tick] = useState(Date.now);
  const running = ['running', 'waiting', 'stalled'].includes(state);
  useEffect(() => {
    if (!running) return;
    const timer = setInterval(() => tick(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [running]);
  const ms = end?.data?.durationMs ?? ((running ? now : stamp(end)) - stamp(turn.start || turn.first));
  const elapsed = Number.isFinite(ms) ? duration(running ? Math.floor(ms / 1000) * 1000 : ms) : '';
  const label = {unknown:'等待事件', running:'运行中', waiting:'等待处理', stalled:'暂时无进展', failed:'失败', interrupted:'已中止'}[state];
  const last = steps.at(-1);
  const description = last && (last.kind === 'reasoning_summary' ? '更新推理摘要' :
    last.data?.files?.[0]?.path || last.text || plan?.find(s => s.status === 'inProgress')?.step || last.title);
  return <span className="cxProgressText">
    <span>{[label || (elapsed ? `已处理 ${elapsed}` : '已完成'), label && elapsed && `已用 ${elapsed}`,
      `${steps.length} 步`, plan && `计划 ${plan.filter(s => s.status === 'completed').length}/${plan.length}`].filter(Boolean).join(' · ')}</span>
    {running && description && <small>{last.live ? '当前' : '最近'}：{description.trim().split('\n')[0]}</small>}
  </span>;
}

function Forward({row, forward}) {
  return row?.seq ? <button type="button" className="cxForward" onClick={() => forward(row.seq)}
    aria-label={`立即转给 Claude #${row.seq}`} title="立即转给 Claude"><Send size={12}/></button> : null;
}

function EventRow({row, forward, links}) {
  const { kind, text, data = {} } = row;
  const command = kind === 'command';
  return <li className="cxEvent" data-image-gallery data-tier={row.tier} data-kind={kind} data-live={row.live || undefined}><span className="cxDot"/>
    <div className="cxEventBody"><div className="cxEventHead"><b>{row.title}</b>{row.live ? <small className="cxLive">实时</small> : <small>#{row.seq}</small>}
      <Forward row={row} forward={forward}/>
    </div>
    {command ? <details><summary>{text || '查看命令'}{data.status && row.live ? ' · 运行中' : ''}</summary><pre>{data.output || text}</pre></details>
      : kind === 'reasoning_summary' ? <details open={row.live || undefined}><summary>查看推理摘要</summary><p>{text}</p></details>
      : ['final_answer', 'commentary', 'plan'].includes(kind) && text ? <ReplyMarkdown text={text} streaming={row.live} links={links}/>
      : text && <p>{text}</p>}
    {data.steps?.length > 0 && <ol className="cxPlan">{data.steps.map((i, j) => <li key={j}><small>{stepStates[i.status] || i.status}</small> {i.step}</li>)}</ol>}
    {data.files?.length > 0 && <ul className="cxFiles">{data.files.map((i, j) => <li key={j}><code>{i.path}</code></li>)}</ul>}
    {data.exit != null && <small>退出码 {data.exit}{data.durationMs != null && ` · ${data.durationMs} ms`}</small>}
    {!command && data.output && <details><summary>{kind === 'diff' ? '查看 diff 节选' : '输出节选'}</summary><pre>{data.output}</pre></details>}
    </div></li>;
}

function Turn({turn, state, divider, forward, links, onBrowse}) {
  const [open, setOpen] = useState(false);
  const { opening, rows, steps, start, end } = turn;
  const seen = <li className="cxSeen">Claude 已看到这里</li>;
  const marker = divider && [opening, start, ...steps, ...rows, end].find(r => r?.seq === divider);
  const inside = open && steps.includes(marker);
  const after = marker && !inside && rows.findLast(row => row.seq <= divider);
  const render = row => <React.Fragment key={rowKey(row)}>
    <EventRow row={row} forward={forward} links={links}/>
    {(row === after || (inside && row === marker) || (row === opening && marker === opening)) && seen}
  </React.Fragment>;
  return <li className="cxTurn"><ol className="cxRows">
    {opening && render(opening)}
    <li className="cxProgress" data-state={state}>
      <div><button type="button" className="cxExpand" aria-expanded={open} onClick={() => {onBrowse(); setOpen(!open)}}>
        <ChevronRight size={14}/><Progress turn={turn} state={state}/>
      </button>
      <Forward row={end?.kind === 'turn_completed' && !end.text ? end : start} forward={forward}/></div>
      {open && (steps.length ? <ol className="cxRows cxSteps">{steps.map(render)}</ol> : <small>暂无过程步骤</small>)}
    </li>
    {marker && !after && !inside && marker !== opening && seen}
    {rows.map(render)}
  </ol></li>;
}

export function CodexTimeline({link, events, live, links, forward, onBrowse}) {
  const [limit, setLimit] = useState(pageSize);
  const turns = useMemo(() => groupTurns(events, live), [events, live]);
  const divider = events.findLast(r => r.seq <= link.seen && r.kind !== 'thread_ready')?.seq;
  return <>
    <div className="cxTrackTitle"><b>活动时间线</b><small>已交付 #{link.seen} / 最新 #{link.head}</small></div>
    {turns.length > limit && <button type="button" onClick={() => {onBrowse(); setLimit(limit + pageSize)}}>显示较早记录 · {Math.min(pageSize, turns.length - limit)} 轮</button>}
    <ol className="cxTimeline">{turns.slice(-limit).map(turn => <Turn key={turn.key} turn={turn}
      state={endings[turn.end?.kind] || (turn.live && link.state !== 'waiting' ? 'running' : turn === turns.at(-1) ? link.state : 'completed')}
      divider={divider} forward={forward} links={links} onBrowse={onBrowse}/>)}</ol>
    {!turns.length && <p className="cxEmpty">还没有 Codex 消息。</p>}
  </>;
}
