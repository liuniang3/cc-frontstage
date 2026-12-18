"""Opt-in, reversible edit of Codex's top-level release delay."""
import json
import os
import re
import tempfile
import threading
import tomllib
from datetime import datetime
from uuid import uuid4

from engine import Problem

KEY = 'thread_unload_delay_secs'
DELAY = 5
PREF = 'codex.releaseDelayEdit'
ASKED = 'codex.releaseDelayAsked'
LINE = re.compile(rb'''(?m)^[ \t]*(?:thread_unload_delay_secs|"thread_unload_delay_secs"|'thread_unload_delay_secs')[ \t]*=[ \t]*([+-]?[0-9][0-9a-fA-F_xob]*)(?=[ \t]*(?:\#|\r?$))''')
BOM = b'\xef\xbb\xbf'


def parse(raw):
    try:
        return tomllib.loads(raw.decode('utf-8-sig'))
    except (ValueError, UnicodeError):
        raise Problem('Codex 的 config.toml 无法解析，原文件未修改。', 409) from None


def replace_value(raw, value):
    if raw.startswith(BOM):
        result, previous = replace_value(raw[len(BOM):], value)
        return BOM + result, previous
    expected = parse(raw)
    expected[KEY] = tomllib.loads(f'{KEY}={value}')[KEY]
    for match in LINE.finditer(raw):
        start, end = match.span(1)
        candidate = raw[:start] + value.encode('ascii') + raw[end:]
        if parse(candidate) == expected:
            return candidate, match[1].decode('ascii')
    raise Problem('无法仅修改 Codex 的卸载延迟键，原文件未修改。', 409)


class ReleaseSettings:
    def __init__(self, home, store):
        self.path, self.store = (home / 'config.toml').absolute(), store
        self.lock = threading.RLock()

    def read(self):
        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            return b''
        except OSError:
            raise Problem('无法读取 Codex 的 config.toml。', 409) from None

    def receipt(self):
        record = json.loads(self.store.preference(PREF) or '{}')
        return record if record.get('path') == str(self.path) else {}

    def info(self):
        with self.lock:
            delay = parse(self.read()).get(KEY)
            active = type(delay) is int and 0 <= delay <= DELAY
            return {'enabled': active, 'managed': bool(self.receipt()), 'delay': delay if type(delay) is int else None,
                    'recommended': DELAY}

    def offer(self):
        with self.lock:
            if self.store.preference(ASKED):
                return False
            try:
                enabled = self.info()['enabled']
            except Problem:
                return False
            if not enabled:
                self.store.set_prefs({ASKED: '1'})
            return not enabled

    def write(self, old, new):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        backup = self.path.with_name(f'config.toml.frontstage-{stamp}-{uuid4().hex[:8]}.bak')
        temp = None
        try:
            # Private on Unix; on Windows the files inherit the CODEX_HOME ACL.
            if self.path.exists() or old:
                with os.fdopen(os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as f:
                    f.write(old)
            with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as f:
                temp = f.name
                f.write(new)
            if self.read() != old:
                raise Problem('Codex 配置已被其他程序修改，请重试。', 409)
            os.replace(temp, self.path)
        except OSError:
            raise Problem('无法保存 Codex 配置，原文件未替换。', 409) from None
        finally:
            if temp and os.path.exists(temp):
                os.unlink(temp)

    def change(self, op, confirmed):
        if confirmed is not True or op not in ('enable', 'undo'):
            raise Problem('请确认你要修改 Codex 的卸载延迟。', 409)
        with self.lock:
            raw = self.read()
            parsed = parse(raw)
            prior = parsed.get(KEY)
            record = self.receipt()
            if op == 'enable':
                if type(prior) is int and 0 <= prior <= DELAY:
                    return self.info()
                if KEY not in parsed:
                    bom = BOM if raw.startswith(BOM) else b''
                    content = raw[len(bom):]
                    entry = f'{KEY} = {DELAY}'.encode() + (b'\r\n' if b'\r\n' in content else b'\n')
                    new, value = bom + entry + content, None
                elif type(prior) is int:
                    new, value = replace_value(raw, str(DELAY))
                else:
                    raise Problem('Codex 卸载延迟不是整数，原文件未修改。', 409)
                expected = {**parsed, KEY: DELAY}
                updated = {PREF: json.dumps({'path': str(self.path), 'value': record.get('value', value)}), ASKED: '1'}
            elif not record:
                return self.info()
            else:
                if prior != DELAY or type(prior) is not int:
                    # Later independent edits win; don't silently restore over them.
                    raise Problem('此键已被手动修改，未覆盖当前设置。', 409)
                value = record['value']
                expected = parsed.copy()
                if value is not None:
                    new, _ = replace_value(raw, value)
                    expected[KEY] = tomllib.loads(f'{KEY}={value}')[KEY]
                else:
                    del expected[KEY]
                    bom = BOM if raw.startswith(BOM) else b''
                    first, _, rest = raw[len(bom):].partition(b'\n')
                    if first.rstrip(b'\r') != f'{KEY} = {DELAY}'.encode():
                        raise Problem('无法确认工作台添加的键仍在原处，原文件未修改。', 409)
                    new = bom + rest
                updated = {PREF: '{}', ASKED: '1'}
            if parse(new) != expected:
                raise Problem('无法只修改 Codex 的卸载延迟，原文件未修改。', 409)
            self.write(raw, new)
            self.store.set_prefs(updated)
            return self.info()
