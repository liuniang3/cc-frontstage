import React, { useId, useLayoutEffect, useRef, useState } from "react";
import { Check, CircleHelp } from "lucide-react";

function questionsFrom(input) {
  const { questions } = JSON.parse(input);
  return (questions || []).map(q => ({ ...q, options: q.options || [] }));
}

function answerFor(q, choice) {
  const { picks = [], other = "" } = choice || {};
  if (!picks.length || picks.includes(q.options.length) && !other.trim()) return null;
  return picks.map(i => i === q.options.length ? other : q.options[i].label).join(", ");
}

export function NativeQuestions({ input, respond, busy, session, waiting, defer, draft, saveDraft, answerKey }) {
  const [qs] = useState(() => questionsFrom(input));
  const { choices = {}, active = 0 } = draft || {};
  const [cursor, setCursor] = useState(() => choices[active]?.picks[0] ?? 0);
  const form = useRef(null), otherInput = useRef(null), scroller = useRef(null), changeFocus = useRef(false), submitButton = useRef(null);
  const base = useId();
  const q = qs[active];
  const selection = choices[active] || { picks: [], other: "" };
  const options = q ? [...q.options, ...(q.freeform !== false ? [{ label: "其他…" }] : [])] : [];
  const other = q?.options.length;
  const OtherInput = q?.isSecret ? "input" : "textarea";
  const setChoices = values => saveDraft({ active, choices: values });
  const focusChoice = i => form.current?.querySelector(`[data-choice="${i}"]`)?.focus();
  const replies = values => qs.map((question, i) => answerFor(question, values[i]));
  const answered = replies(choices).filter(Boolean).length;
  function go(i, values = choices) {
    if (i < 0 || i >= qs.length) return;
    if (active === i) { focusChoice(cursor); return; }
    changeFocus.current = true;
    setCursor(values[i]?.picks[0] ?? 0);
    saveDraft({ active: i, choices: values });
  }
  useLayoutEffect(() => {
    if (!changeFocus.current) return;
    changeFocus.current = false;
    if (scroller.current) scroller.current.scrollTop = 0;
    focusChoice(choices[active]?.picks[0] ?? 0);
  }, [active]);
  function choose(i) {
    const picks = q.multiSelect
      ? selection.picks.includes(i) ? selection.picks.filter(j => j !== i) : [...selection.picks, i]
      : [i];
    const values = { ...choices, [active]: { ...selection, picks } };
    setChoices(values);
    if (i === other && picks.includes(other)) requestAnimationFrame(() => otherInput.current?.focus());
    return values;
  }
  function submit(values) {
    const answers = replies(values);
    if (!busy && answers.length && answers.every(Boolean)) {
      respond("allow", Object.fromEntries(qs.map((question, i) => [answerKey ? question[answerKey] : question.question, answers[i]])));
    }
  }
  function advance(values) {
    const answers = replies(values);
    if (!answers[active]) return;
    const next = answers.findIndex((value, i) => !value && i > active);
    const open = next >= 0 ? next : answers.findIndex(value => !value);
    if (open >= 0) go(open, values); else submit(values);
  }
  function onChoiceKey(e, i) {
    if (e.isComposing || e.nativeEvent.isComposing || e.keyCode === 229 || e.altKey || e.metaKey || e.ctrlKey) return;
    const step = { ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1 }[e.key];
    if (step) {
      e.preventDefault();
      focusChoice((i + step + options.length) % options.length);
    } else if (/^[1-9]$/.test(e.key) && Number(e.key) <= options.length) {
      e.preventDefault();
      const target = Number(e.key) - 1;
      focusChoice(target);
      choose(target);
    } else if (e.key === "Tab") {
      if (!e.shiftKey && i === other && selection.picks.includes(other)) return;
      const next = active + (e.shiftKey ? -1 : 1);
      if (next >= 0 && next < qs.length) { e.preventDefault(); go(next); }
      else if (!e.shiftKey && answered === qs.length) { e.preventDefault(); submitButton.current?.focus(); }
    } else if (e.key === "Enter") {
      e.preventDefault();
      if (i === other && (!selection.picks.includes(other) || !selection.other.trim())) {
        if (!selection.picks.includes(other)) choose(other); else otherInput.current?.focus();
        return;
      }
      if (q.multiSelect) { choose(i); return; }
      advance(selection.picks.includes(i) ? choices : choose(i));
    }
  }

  return <form className="questionForm" ref={form} onSubmit={e => { e.preventDefault(); submit(choices); }}>
    <div className="questionNavigation">
      <div className="questionProgress"><span>会话：{session}</span><strong aria-live="polite">已答 {answered} / {qs.length}</strong></div>
      {qs.length > 1 && <div className="questionTabs" role="tablist" aria-label="问题列表">
        {qs.map((item, i) => <button type="button" role="tab" key={i} id={`${base}-tab${i}`} aria-controls={i === active ? `${base}-panel` : undefined}
          aria-selected={i === active} aria-label={`第 ${i + 1} 题${item.header ? `：${item.header}` : ""}，${answerFor(item, choices[i]) ? "已回答" : "未回答"}`}
          onClick={() => go(i)} disabled={busy}>
          {answerFor(item, choices[i]) ? <Check size={13} aria-hidden="true"/> : <span aria-hidden="true">{i + 1}</span>}
          <span>{item.header || `第 ${i + 1} 题`}</span>
        </button>)}
      </div>}
    </div>
    {q && <div className="questionScroll" ref={scroller} id={`${base}-panel`} role={qs.length > 1 ? "tabpanel" : undefined} aria-labelledby={qs.length > 1 ? `${base}-tab${active}` : undefined}>
      <section className="questionSection" aria-label={`第 ${active + 1} 题`}>
        <div className="questionHeading"><span className="questionTag">{q.header || `问题 ${active + 1}`}</span><small>{q.multiSelect ? "可多选" : "单选"}</small></div>
        <h3>{q.question}</h3>
        <div className="questionOptions" role="group" aria-label={q.multiSelect ? "可多选的答案" : "单选答案"}>
          {options.map((option, i) => {
            const picked = selection.picks.includes(i);
            return <div className="questionOptionRow" key={i}>
              <button type="button" className="questionOption" aria-pressed={picked} aria-label={option.label} aria-describedby={option.description ? `${base}-desc${i}` : undefined} data-choice={i}
                data-question-autofocus={i === cursor ? "" : undefined} data-multi={!!q.multiSelect} tabIndex={cursor === i ? 0 : -1}
                aria-expanded={i === other ? picked : undefined} aria-controls={i === other && picked ? `${base}-other` : undefined}
                onFocus={() => setCursor(i)} onClick={() => choose(i)} onKeyDown={e => onChoiceKey(e, i)} disabled={busy}>
                <span className="questionOptionMark" aria-hidden="true">{picked && <Check size={13}/>}</span>
                <span className="questionOptionCopy"><strong>{option.label}</strong>{option.description && <small id={`${base}-desc${i}`}>{option.description}</small>}</span>
                {i < 9 && <kbd aria-hidden="true">{i + 1}</kbd>}
              </button>
              {typeof option.preview === "string" && option.preview && <pre className="questionPreview" aria-label={`${option.label} 预览`}>{option.preview}</pre>}
              {i === other && picked && <OtherInput id={`${base}-other`} ref={otherInput} className="questionOther" aria-label="自定义答案"
                rows={q.isSecret ? undefined : 2} type={q.isSecret ? "password" : undefined} autoComplete="off" placeholder="输入你的回答…" value={selection.other} disabled={busy}
                onChange={e => setChoices({ ...choices, [active]: { ...selection, other: e.target.value } })}
                onKeyDown={e => {
                  if (e.nativeEvent.isComposing || e.keyCode === 229 || e.altKey || e.ctrlKey || e.metaKey) return;
                  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); advance(choices); }
                  else if (e.key === "Tab" && !e.shiftKey && active + 1 < qs.length) { e.preventDefault(); go(active + 1); }
                }}/>}
            </div>;
          })}
        </div>
      </section>
    </div>}
    <div className="questionFooter">
      <small className="questionKeys">方向键移动 · 数字键选择 · Tab 切题 · Enter 确认</small>
      <div className="questionActions">
        <button type="button" className="quiet questionSkip" onClick={() => respond("deny")} disabled={busy}>跳过</button>
        <button type="button" className="questionLater" onClick={defer} disabled={busy} title={waiting > 1 ? `另有 ${waiting - 1} 项待处理` : undefined}>稍后处理</button>
        <button type="submit" className="primary" ref={submitButton} disabled={busy || !qs.length || answered !== qs.length}>{busy ? "提交中…" : "提交回答"}</button>
      </div>
    </div>
  </form>;
}

export function QuestionHistory({ activity, imported }) {
  const events = imported || activity?.questionHistory || activity?.events?.filter(row => row.questionState);
  if (!events?.length) return null;
  return <div className="questionHistory" role="group" aria-label="Claude Code 提问记录">
    {events.map(row => <section key={row.id}>
      <div className="questionHistoryTitle"><CircleHelp size={14} aria-hidden="true"/> Claude Code 提问 <small>{row.questionState === "skipped" ? "已跳过" : "已回答"}</small></div>
      <dl>{row.questions.map((q, i) => <React.Fragment key={i}>
        <dt>{q.header && <span className="questionTag">{q.header}</span>}{q.question}</dt>
        <dd>{q.answer || "未作答"}</dd>
      </React.Fragment>)}</dl>
    </section>)}
  </div>;
}
