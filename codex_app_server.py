"""Public Codex App Server, newline-delimited JSON-RPC over an owned stdio process."""

import base64
import json
import os
import queue
import re
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

from app_version import VERSION

from codex_events import tidy
from engine import HIDDEN, Problem, WIN

MINIMUM = (0, 177, 1)
MINIMUM_TEXT = '.'.join(map(str, MINIMUM))


class RpcError(Problem):
    def __init__(self, error):
        text = str(error.get('message', ''))
        self.writer = 'already has an active writer' in text
        self.code = error.get('code')
        super().__init__(
            'Codex 桌面端仍在使用这个会话 · 只读。' if self.writer else
            tidy(text, 360) or 'Codex 拒绝了请求。', 409,
        )


class Disconnected(Problem):
    def __init__(self, message='Codex App Server 已断开。', *, uncertain=False):
        super().__init__(message, 503)
        self.uncertain = uncertain


@dataclass(frozen=True)
class Cli:
    command: tuple
    path: Path
    version: str


def signed_desktop(root):
    if not WIN or not root.is_dir():
        return []
    # Verify and sort the locally installed Desktop candidates as a single OS call.
    shell = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    env = {**os.environ, 'CCFRONTSTAGE_SIGNATURE_ROOT': str(root)}
    script = r'''
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$ProgressPreference = "SilentlyContinue"
$env:PSModulePath = Join-Path $PSHOME "Modules"
Import-Module (Join-Path $PSHOME "Modules/Microsoft.PowerShell.Security/Microsoft.PowerShell.Security.psd1") -ErrorAction Stop
Get-ChildItem -LiteralPath $env:CCFRONTSTAGE_SIGNATURE_ROOT -Directory |
 Sort-Object CreationTimeUtc, LastWriteTimeUtc -Descending | ForEach-Object {
  $file = Join-Path $_.FullName 'codex.exe'
  if (Test-Path -LiteralPath $file -PathType Leaf) {
   $s = Get-AuthenticodeSignature -LiteralPath $file
   if ($s.Status -eq 'Valid' -and $s.SignerCertificate.Subject -match '(?i)(^|,\s*)CN=.?OpenAI\b') { $file }
  }
 }
'''
    try:
        result = subprocess.run([str(shell), '-NoProfile', '-NonInteractive', '-EncodedCommand', base64.b64encode(script.encode('utf-16le')).decode('ascii')],
                                env=env, capture_output=True, timeout=12, creationflags=HIDDEN)
        return [Path(p.strip()) for p in result.stdout.decode('utf-8', 'replace').splitlines() if p.strip()]
    except (OSError, subprocess.TimeoutExpired):
        return []


def candidates():
    desktop_root = Path(os.getenv('LOCALAPPDATA') or Path.home() / 'AppData/Local') / 'OpenAI/Codex/bin'
    for path in signed_desktop(desktop_root):
        yield (str(path),), path
    folders = [Path(p.strip('"')) for p in os.get_exec_path() if Path(p.strip('"')).is_absolute()]
    for folder in folders:
        path = folder / ('codex.exe' if WIN else 'codex')
        if path.is_file() and not path.resolve().is_relative_to(desktop_root.resolve()):
            yield (str(path),), path
        if WIN:
            # Standard npm install: invoke the installed package with Node, not a shell shim.
            pkg = folder / 'node_modules/@openai/codex'
            node = next((d / 'node.exe' for d in (folder, *folders) if (d / 'node.exe').is_file()), None)
            try:
                meta = json.loads((pkg / 'package.json').read_text('utf-8-sig'))
                entry = meta['bin']; entry = entry.get('codex') if isinstance(entry, dict) else entry
                js = (pkg / entry).resolve()
                if node and meta['name'] == '@openai/codex' and js.is_relative_to(pkg.resolve()) and js.is_file():
                    yield (str(node), str(js)), js
            except (OSError, TypeError, KeyError, ValueError):
                pass


def find_cli():
    older = None
    for command, path in candidates():
        try:
            done = subprocess.run([*command, '--version'], capture_output=True, timeout=8,
                                  creationflags=HIDDEN)
        except (OSError, subprocess.TimeoutExpired):
            continue
        m = re.search(rb'\bcodex-cli\s+(\d+)\.(\d+)\.(\d+)([^\s]*)', done.stdout)
        if done.returncode or not m:
            continue
        ver = m[0].split()[-1].decode('ascii', 'replace')
        if tuple(int(n) for n in m.groups()[:3]) >= MINIMUM:
            return Cli(command, path, ver)
        older = older or Cli(command, path, ver)
    if older:
        raise Problem(f'检测到 Codex CLI {older.version}（{older.path}）；请更新到 {MINIMUM_TEXT} 或以上。', 409)
    raise Problem(f'找不到官方 Codex CLI。请安装 Codex 桌面端，或将 {MINIMUM_TEXT} 及以上的官方 CLI 加入 PATH。', 409)


def child_environment(home):
    # Do not inherit a parent Codex chat's identity, tool connection or session IDs.
    # Codex does its own login using its home and the OS credential store.
    related = ('CODEX_', 'ANTHROPIC_', 'CLAUDE_CODE_OAUTH_', 'CLAUDE_CODE_AUTH_')
    env = {k: os.environ[k] for k in os.environ if not k.upper().startswith(related)
           and k.upper() not in ('OPENAI_API_KEY', 'OPENAI_AUTH_TOKEN', 'CHATGPT_ACCESS_TOKEN')}
    return {**env, 'CODEX_HOME': str(home)}


class AppServer:
    def __init__(self, home, workspace, on_message, on_exit, *, resolve=find_cli, unload_delay=0):
        self.home, self.workspace = Path(home).absolute(), workspace
        self.on_message, self.on_exit, self.resolve = on_message, on_exit, resolve
        self.unload_delay = unload_delay
        self.guard = threading.RLock()
        self.launch = threading.Lock()
        self.writer = threading.Lock()
        self.process = None
        self.generation = self.serial = 0
        self.pending = {}
        self.cli = None
        self.problem = ''
        self.probe_after = 0.0
        self.closed = False

    def ensure(self):
        import time

        with self.launch:
            if self.closed:
                raise Disconnected()
            if self.online():
                return self.generation
            if self.problem and time.monotonic() < self.probe_after:
                raise Problem(self.problem, 503)
            try:
                cli = self.cli = self.resolve()
                cmd = [*cli.command, 'app-server', '--stdio']
                if self.unload_delay is not None:
                    cmd += ['-c', f'thread_unload_delay_secs={self.unload_delay}']
                env = child_environment(self.home)
                proc = subprocess.Popen(cmd, cwd=self.workspace, env=env,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                        creationflags=HIDDEN)
                with self.guard:
                    self.generation += 1
                    generation = self.generation
                    self.process = proc
                threading.Thread(target=self.read, args=(proc, generation), daemon=True, name='codex-stdio').start()
                self.call(generation, 'initialize', {'clientInfo': {'name': 'cc_frontstage',
                          'title': 'CC Frontstage', 'version': VERSION}, 'capabilities': {'experimentalApi': True}}, timeout=12)
                self.write(generation, {'method': 'initialized', 'params': {}})
            except (Problem, OSError) as exc:
                if self.process:
                    self.stop_process(self.process)
                self.problem = str(exc) if isinstance(exc, Problem) else '无法启动官方 Codex CLI。'
                self.probe_after = time.monotonic() + 5
                raise Problem(self.problem, 503) from None
            self.problem = ''
            return generation

    def online(self):
        with self.guard:
            return self.process is not None and self.process.poll() is None

    def info(self):
        return {'running': self.online(), 'path': str(self.cli.path) if self.cli else '',
                'version': self.cli.version if self.cli else '', 'problem': self.problem}

    def write(self, gen, payload):
        raw = (json.dumps(payload, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
        with self.writer:
            with self.guard:
                proc = self.process if self.generation == gen else None
            if not proc or proc.poll() is not None:
                raise Disconnected()
            try:
                proc.stdin.write(raw)
                proc.stdin.flush()
            except (OSError, ValueError):
                raise Disconnected(uncertain=True) from None

    def call(self, gen, method, params, *, timeout=18):
        slot = queue.Queue()
        with self.guard:
            self.serial += 1
            rid = self.serial
            self.pending[gen, rid] = slot
        try:
            self.write(gen, {'id': rid, 'method': method, 'params': params})
            try:
                msg = slot.get(timeout=timeout)
            except queue.Empty:
                raise Disconnected('Codex 没有及时确认请求。', uncertain=True) from None
            if msg is None:
                raise Disconnected(uncertain=True)
            if 'error' in msg:
                raise RpcError(msg['error'])
            return msg.get('result') or {}
        finally:
            with self.guard:
                self.pending.pop((gen, rid), None)

    def reply(self, gen, rid, *, result=None, error=None):
        self.write(gen, {'id': rid, **({'error': error} if error else {'result': result})})

    def read(self, proc, gen):
        try:
            for line in proc.stdout:
                try:
                    msg = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(msg, dict):
                    continue
                if 'id' in msg and 'method' not in msg:
                    with self.guard:
                        slot = self.pending.get((gen, msg['id']))
                    if slot:
                        slot.put(msg)
                    continue
                try:
                    self.on_message(gen, msg)
                except (Problem, TypeError, ValueError, KeyError):
                    if 'id' in msg:
                        try:
                            self.reply(gen, msg['id'], error={'code': -32603, 'message': 'Could not display the request.'})
                        except Disconnected:
                            pass
        finally:
            with self.guard:
                if self.process is proc:
                    self.process = None
                for (g, _), slot in self.pending.items():
                    if g == gen:
                        slot.put(None)
            proc.stdout.close()
            self.on_exit(gen)

    def stop_process(self, proc):
        with self.writer:
            try:
                proc.stdin.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()

    def close(self):
        self.closed = True
        with self.launch:
            with self.guard:
                proc = self.process
            if proc:
                self.stop_process(proc)
