"""Install a signed Windows EXE. Stage beside the portable binary; never move its data folder."""

import contextlib, hashlib, json, os, re, shutil, subprocess, sys, tempfile, threading, time
from pathlib import Path
from engine import HIDDEN, Problem, kill_owned
from app_version import LEGACY_EXE, PROGRAM_NAMES, VERSION
from update_crypto import manifest, sha_file, version_key
from update_feed import Feed
from profiles import OLD_NAMES, update_status_root

STAGE = re.compile(r"\.inkharbor-update-[0-9a-f]{32}\Z")
FILES = {
    *PROGRAM_NAMES,
    "update.json",
    "update.sig",
    "from.sha256",
    "ready",
    "go",
    "ack",
    "installed",
    "previous.bak",
    "replace.new",
}
RESULTS = {
    "ok": "更新已安装。",
    "restored": "新版未能正常启动，已经恢复旧版。",
    "unchanged": "程序未被替换。请关闭其他 CC Frontstage 窗口，或检查安装目录写权限，然后再试。",
    "recovery": "自动恢复未完成。请关闭工作台，使用同一目录下更新暂存文件夹中的 previous.bak 恢复，或重新解压便携包。",
}


def regular(p):
    return p.is_file() and not p.is_symlink() and not p.is_junction()


def good_stage(p):
    return (
        bool(STAGE.fullmatch(p.name))
        and p.is_dir()
        and not p.is_symlink()
        and not p.is_junction()
    )


def cleanup(p):
    if not good_stage(p):
        return False
    for x in p.iterdir():
        if x.name not in FILES or not regular(x):
            return False
    for n in FILES:
        try:
            (p / n).unlink(missing_ok=True)
        except OSError:
            pass
    try:
        p.rmdir()
        return True
    except OSError:
        return False


def new_stage(folder):
    import uuid

    p = folder / (".inkharbor-update-" + uuid.uuid4().hex)
    p.mkdir(mode=0o700)
    return p


def status_file(root, code=None):
    p = root / "update-result.json"
    if code is None:
        try:
            return RESULTS.get(json.loads(p.read_text("utf-8")).get("result"), "")
        except (OSError, ValueError, AttributeError):
            return ""
    try:
        with tempfile.NamedTemporaryFile(
            dir=root, delete=False, mode="w", encoding="utf-8"
        ) as f:
            json.dump({"result": code}, f)
            q = Path(f.name)
        q.replace(p)
    except OSError:
        pass


def start_app(exe, args):
    return subprocess.Popen(
        [str(exe), *args],
        cwd=exe.parent,
        env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=HIDDEN,
    )


def spin(predicate, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.15)
    return bool(predicate())


def idle(d):
    if d.closing or d.has_activity():
        raise Problem("请先处理进行中的回复、后台任务或终端输入，再安装更新。", 409)


class Updater:
    def __init__(self, root, launch_args):
        self.root = root
        self.args = launch_args
        self.feed = Feed()
        self.lock = threading.Lock()

    @contextlib.contextmanager
    def once(self):
        if not self.lock.acquire(False):
            raise Problem("正在处理一个更新操作，请稍候。", 409)
        try:
            yield
        finally:
            self.lock.release()

    def check(self):
        with self.once():
            m, _, _, _ = self.feed.latest()
            return {
                "current": VERSION,
                "latest": m["version"],
                "available": version_key(m["version"]) > version_key(VERSION),
                "size": m["bytes"],
                "installable": bool(
                    getattr(sys, "frozen", False)
                    and os.name == "nt"
                    and Path(sys.executable).name in PROGRAM_NAMES
                ),
            }

    def install(self, expected, d):
        version_key(expected)
        if not getattr(sys, "frozen", False) or os.name != "nt":
            raise Problem("自动安装只用于 Windows 便携版，请从发行包启动。", 409)
        target = Path(sys.executable)
        if target.name not in PROGRAM_NAMES or not regular(target):
            raise Problem("请保留原可执行文件名，或手动解压新版。", 409)
        with self.once():
            with d.lock:
                idle(d)
            m, raw, sig, asset = self.feed.latest()
            if m["version"] != expected or version_key(expected) <= version_key(
                VERSION
            ):
                raise Problem("没有可安装的所选新版本。请重新检查更新。", 409)
            stage = None
            handed = False
            proc = None
            try:
                stage = new_stage(target.parent)
                candidate = stage / target.name
                (stage / "update.json").write_bytes(raw)
                (stage / "update.sig").write_bytes(sig)
                with candidate.open("xb") as f:
                    n = self.feed.download(asset, m["bytes"], f)
                if (
                    n != m["bytes"]
                    or candidate.stat().st_size != m["bytes"]
                    or sha_file(candidate) != m["sha256"]
                ):
                    raise Problem("安装文件长度或 SHA-256 不匹配，旧版本未改变。", 422)
                (stage / "from.sha256").write_text(sha_file(target), "ascii")
                with d.lock:
                    idle(d)
                    proc = start_app(
                        candidate, ["--finish-update", str(os.getpid()), *self.args]
                    )
                    ready = stage / "ready"
                    if (
                        not spin(lambda: ready.exists() or proc.poll() is not None, 18)
                        or not ready.exists()
                        or proc.poll() is not None
                    ):
                        raise Problem(
                            "未进入安装状态。请关闭其他更新窗口，检查目录权限后重试。",
                            409,
                        )
                    (stage / "go").touch(exist_ok=False)
                    d.closing = True
                    handed = True
                return {"restarting": True, "version": expected}
            except OSError:
                raise Problem(
                    "更新文件无法写入。请将便携包解压到可写目录，当前版本未改变。", 409
                )
            finally:
                if not handed:
                    if proc and proc.poll() is None:
                        kill_owned(proc)
                        proc.wait(timeout=8)
                    if stage:
                        cleanup(stage)


def replace_retry(src, dest, seconds=16):
    end = time.monotonic() + seconds
    while True:
        try:
            os.replace(src, dest)
            return
        except PermissionError:
            if time.monotonic() >= end:
                raise
            time.sleep(0.28)


def swap_and_restart(stage, target, info, args, root):
    backup = stage / "previous.bak"
    new = stage / "replace.new"
    swapped = False
    child = None
    try:
        # The original stays in place through staging; final switch is a same-volume replace.
        old = (stage / "from.sha256").read_text("ascii")
        if (
            not re.fullmatch("[a-f0-9]{64}", old)
            or not regular(target)
            or old != sha_file(target)
        ):
            raise ValueError()
        if any(p.exists() for p in (backup, new, stage / "ack")):
            raise ValueError()
        shutil.copyfile(target, backup)
        shutil.copyfile(stage / target.name, new)
        if (
            sha_file(backup) != old
            or sha_file(new) != info["sha256"]
            or sha_file(target) != old
        ):
            raise ValueError()
        replace_retry(new, target)
        swapped = True
        child = start_app(target, [*args, "--update-receipt", stage.name])
        ack = stage / "ack"
        # A brand transition may copy the legacy browser and image profiles
        # before the first launch acknowledges. The old data remains intact.
        ready_timeout = 180 if root.name in OLD_NAMES else 55
        if (
            not spin(lambda: ack.exists() or child.poll() is not None, ready_timeout)
            or not ack.exists()
            or ack.read_text("ascii") != info["version"]
            or child.poll() is not None
        ):
            raise RuntimeError()
        status_file(update_status_root(root), "ok")
        (stage / "installed").touch()
        return "ok"
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        if child and child.poll() is None:
            kill_owned(child)
        outcome = "unchanged"
        try:
            if swapped:
                if (
                    not regular(backup)
                    or sha_file(backup) != old
                    or sha_file(target) != info["sha256"]
                ):
                    raise ValueError()
                replace_retry(backup, target)
                outcome = "restored"
            if not regular(target) or sha_file(target) != old:
                raise ValueError()
            status_file(root, outcome)
            start_app(target, args)
        except (OSError, ValueError, UnboundLocalError):
            outcome = "recovery"
            status_file(root, outcome)
        return outcome


def finish_update(parent, root, args):
    # This mode only executes from a signed staged copy and never accepts a target filename or URL.
    if os.name != "nt" or not getattr(sys, "frozen", False) or parent <= 0:
        return 1
    exe = Path(sys.executable)
    stage = exe.parent
    target = stage.parent / exe.name
    if exe.name not in PROGRAM_NAMES or not good_stage(stage) or not regular(target):
        return 1
    raw, sig = (stage / "update.json").read_bytes(), (stage / "update.sig").read_bytes()
    try:
        m = manifest(raw, sig)
    except Problem:
        if exe.name != LEGACY_EXE:
            raise
        # Compatibility applies only to an old updater's local handoff, never discovery.
        m = manifest(raw, sig, legacy=True)
    if (
        m["version"] != VERSION
        or exe.stat().st_size != m["bytes"]
        or sha_file(exe) != m["sha256"]
        or (stage / "go").exists()
    ):
        return 1
    import ctypes as c, msvcrt

    k = c.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.argtypes = [c.c_uint32, c.c_int, c.c_uint32]
    k.OpenProcess.restype = c.c_void_p
    k.WaitForSingleObject.argtypes = [c.c_void_p, c.c_uint32]
    k.CloseHandle.argtypes = [c.c_void_p]
    ph = k.OpenProcess(0x00100000, 0, parent)
    if not ph:
        return 1
    try:
        with (target.parent / ".inkharbor-update.lock").open("a+b") as lock:
            if lock.tell() == 0:
                lock.write(b"0")
                lock.flush()
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            (stage / "ready").touch(exist_ok=False)
            if not spin((stage / "go").exists, 25):
                return 1
            if k.WaitForSingleObject(ph, 30000) != 0:
                status_file(root, "unchanged")
                return 1
            return 0 if swap_and_restart(stage, target, m, args, root) == "ok" else 1
    finally:
        k.CloseHandle(ph)


def acknowledge(name):
    if not name or not STAGE.fullmatch(name) or not getattr(sys, "frozen", False):
        return
    target = Path(sys.executable)
    stage = target.parent / name
    if not good_stage(stage) or not (stage / "go").is_file():
        return
    (stage / "ack").write_text(VERSION, "ascii")

    # Wait until the installer is done with rollback data and has released its EXE.
    def later():
        for _ in range(75):
            time.sleep(1)
            if not (stage / "installed").is_file():
                continue
            try:
                (stage / target.name).unlink()
            except PermissionError:
                continue
            except FileNotFoundError:
                return
            except OSError:
                return
            cleanup(stage)
            return

    threading.Thread(target=later, daemon=True).start()
