"""Project only user-visible fields of public App Server events (never raw reasoning)."""

import hashlib
import json
import re

from codex_events import KINDS, LABELS, tidy

APP_LABELS = {**LABELS, 'user_message': '用户消息', 'diff': '改动摘要', 'final_answer': 'Codex 回复', 'thread_ready':'Codex 会话已创建'}


def event(kind, turn, item='', text='', data=None, *, title=None, ts=''):
    identity = [kind, turn, item] if item else [kind, turn]
    key = hashlib.sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return {'key': key, 'kind': kind, 'turn': turn, 'title': title or APP_LABELS[kind],
            'tier': 2 if kind == 'thread_ready' else KINDS.get(kind, 0), 'text': text, 'data': data or {}, 'ts': ts}


def item_event(item, turn):
    kind, key = item.get('type'), item.get('id')
    if not key:
        return
    d = {'item': key}
    if kind == 'userMessage':
        text = '\n'.join(i.get('text') or '' for i in item.get('content', []) if i.get('type') == 'text')
        return event('user_message', turn, key, tidy(text, 64000), d)
    if kind == 'agentMessage':
        if item.get('phase') not in (None, 'commentary', 'final_answer'):
            return
        k = 'commentary' if item.get('phase') == 'commentary' else 'final_answer'
        return event(k, turn, key, tidy(item.get('text'), None), d)
    if kind == 'reasoning':
        text = '\n\n'.join(x for x in item.get('summary', []) if isinstance(x, str))
        return event('reasoning_summary', turn, key, tidy(text, 16000), d) if text else None
    if kind == 'plan':
        return event('plan', turn, key, tidy(item.get('text'), 16000), d)
    if kind == 'commandExecution':
        d.update(exit=item.get('exitCode'), durationMs=item.get('durationMs'), status=item.get('status'),
                 output=tidy(item.get('aggregatedOutput'), 4000))
        return event('command', turn, key, tidy(item.get('command'), 1500), d)
    if kind == 'webSearch':
        return event('web_search', turn, key, tidy(item.get('query'), 350), d)
    if kind == 'fileChange':
        changes = [{'path': tidy(i.get('path'), 512), 'kind': (i.get('kind') or {}).get('type')}
                   for i in item.get('changes', [])]
        d.update(files=changes, status=item.get('status'))
        return event('file_change', turn, key, data=d)


def turn_event(turn):
    kind = {'completed': 'turn_completed', 'interrupted': 'turn_interrupted',
            'failed': 'turn_failed', 'inProgress': 'turn_started'}.get(turn.get('status'))
    if kind:
        duration = turn.get('durationMs')
        data = {'durationMs': duration} if kind == 'turn_completed' and type(duration) is int else {}
        return event(kind, turn['id'], text=tidy((turn.get('error') or {}).get('message'), 400), data=data)


def plan_event(p):
    steps = [{'step': tidy(s.get('step'), 800), 'status': s.get('status')} for s in p['plan']]
    explanation = tidy(p.get('explanation'), 1200)
    return event('plan', p['turnId'], json.dumps([steps, explanation], ensure_ascii=False),
                 explanation, {'steps': steps})


def diff_event(p):
    raw = p['diff']
    plus = len(re.findall(r'^\+(?!\+\+)', raw, re.M))
    minus = len(re.findall(r'^-(?!--)', raw, re.M))
    files = sum(1 for row in raw.splitlines() if row.startswith('diff --git '))
    excerpt = tidy(raw, 12000)
    return event('diff', p['turnId'], hashlib.sha256(raw.encode()).hexdigest(),
                 f'{files} 个文件 · +{plus} / −{minus}', {'output': excerpt})


COMMAND = 'item/commandExecution/requestApproval'
FILE = 'item/fileChange/requestApproval'
QUESTION = 'item/tool/requestUserInput'


def request_details(method, p):
    if method == QUESTION:
        questions = [{k: q[k] for k in ('id', 'isOther', 'isSecret') if k in q} |
                     {'header': tidy(q.get('header'), 150), 'question': tidy(q.get('question'), 3200),
                      'options': [{'label': tidy(o.get('label'), 500), 'description': tidy(o.get('description'), 3200)}
                                  for o in q.get('options') or []]} for q in p['questions']]
        return {'kind': 'question', 'title': 'Codex 正在提问', 'questions': questions}
    if method in (COMMAND, FILE):
        decisions = ['accept', 'acceptForSession', 'decline', 'cancel']
        if p.get('availableDecisions') is not None:
            decisions = [x for x in decisions if x in p['availableDecisions']]
        return {'kind': 'approval', 'title': '批准 Codex 命令？' if method == COMMAND else '批准 Codex 文件改动？',
                'reason': tidy(p.get('reason'), 1200), 'command': tidy(p.get('command'), 2000),
                'cwd': tidy(p.get('cwd') or p.get('grantRoot'), 1000), 'decisions': decisions}
