"""CC Frontstage desktop launcher + authenticated loopback web server."""

import argparse, errno, hmac, json, mimetypes, os, re, secrets, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
from app_version import DISPLAY_NAME, PRODUCT
from engine import Problem, WIN, open_switch
from profiles import ProfileBusy, choose_profile, default_data_root, instance_lock
from quota import PORTAL
from desktop_host import ACTIONS, Desktop, activate_existing, refresh_legacy_install
from service import Desk
from attachments import MAX_TURN_BODY
from image_preview import IMAGE_ID, image_type
from update_install import Updater, acknowledge, finish_update, status_file

ASSETS = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "web"
UUID = r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
KATEX_FONT = re.compile(r"/fonts/KaTeX_[A-Za-z0-9]+-[A-Za-z]+\.woff2")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    request_queue_size = 64  # The initial view fetches layout, preferences and health concurrently.

    def handle_error(self, request, client_address):
        pass  # Never dump a prompt, key, or token to a log.


def open_local_server(server_class, handler_class):
    # Windows may be configured to use low ephemeral ports. Port 0 can then
    # select a port browsers refuse (e.g. 1719). Pick only dynamic/private
    # high ports and let bind atomically resolve collisions; still loopback only.
    last_error = None
    for _ in range(64):
        port = 49152 + secrets.randbelow(16384)
        try:
            return server_class(("127.0.0.1", port), handler_class)
        except OSError as e:
            if e.errno not in (errno.EADDRINUSE, errno.EACCES) and getattr(e, "winerror", None) not in (10013, 10048):
                raise
            last_error = e
    raise OSError("没有可用的本机工作台端口。") from last_error


class Handler(BaseHTTPRequestHandler):
    server_version = PRODUCT
    sys_version = ""
    protocol_version = "HTTP/1.0"

    def log_message(self, *args):
        pass

    def reply(self, code, body=b"", mime="application/json; charset=utf-8"):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.headers_for(code, mime, len(body))
        self.wfile.write(body)

    def headers_for(self, code, mime, length):
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; sandbox" if mime.startswith("image/") else
            "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data: blob: https: http:; font-src 'self'; base-uri 'none'; object-src 'none'; frame-ancestors 'none'; form-action 'none'",
        )
        self.end_headers()

    def serve_image(self, path):
        import shutil
        try:
            fp = path.open("rb")
        except OSError:
            raise Problem("找不到图片。", 404) from None
        with fp:
            mime = image_type(fp.read(8192), path.name)
            if not mime:
                raise Problem("不是可预览的图片。", 404)
            fp.seek(0)
            self.headers_for(200, mime, os.fstat(fp.fileno()).st_size)
            shutil.copyfileobj(fp, self.wfile)

    def body(self, max_size=800_000):
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            raise Problem("仅接受 JSON。", 415)
        try:
            n = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            n = -1
        if not 0 <= n <= max_size:
            raise Problem("请求太大或长度不正确。", 413)
        try:
            d = json.loads(self.rfile.read(n))
        except (ValueError, UnicodeError):
            raise Problem("请求内容无效。")
        if not isinstance(d, dict):
            raise Problem("请求格式无效。")
        return d

    def dispatch(self):
        host = f"127.0.0.1:{self.server.server_port}"
        origin = "http://" + host
        if self.headers.get("Host") != host or self.headers.get("Origin") not in (
            None,
            origin,
        ):
            raise Problem("只接受本机工作台请求。", 403)
        u = urlsplit(self.path)
        p = u.path
        method = self.command
        broker = re.fullmatch(r"/frontstage/codex/([0-9a-f-]{36})", p)
        if broker and method == "POST":
            cx = self.server.desk.codex; cid = broker[1]
            if not cx.authorized(cid, self.headers.get("Authorization", "")):
                raise Problem("协作连接未授权。", 403)
            body = self.body(); args = body.get("arguments") or {}
            if not isinstance(args, dict): raise Problem("参数无效。")
            result = cx.tool(cid, body.get("name"), args)
            return self.reply(200, result)
        if p.startswith("/api/"):
            provided = self.headers.get("Authorization", "").encode("utf-8")
            expected = ("Bearer " + self.server.token).encode()
            if not hmac.compare_digest(provided, expected):
                raise Problem("当前页面未解锁。请重新双击 InkHarbor 打开。", 401)
            if method != "GET" and self.headers.get("Origin") != origin:
                raise Problem("此操作须从工作台发起。", 403)
            self.server.touched = time.monotonic()
            d = self.server.desk
            if p == '/api/codex/release-settings':
                if method == 'GET':
                    return self.reply(200, d.codex.release_settings.info())
                if method == 'POST':
                    body = self.body()
                    return self.reply(200, d.codex.release_settings.change(body.get('action'), body.get('confirm')))
            cx = re.fullmatch("/api/chats/" + UUID + "/codex/([a-z]+)", p)
            if cx and (method == "POST" or (method == "GET" and cx[2] == "state")):
                return self.reply(200, d.codex.ui(cx[1], cx[2], self.body() if method == "POST" else {}))
            if p == "/api/health" and method == "GET":
                return self.reply(
                    200, {**d.health(), "lastUpdate": status_file(d.root), "desktop": bool(getattr(self.server, "desktop", None))}
                )
            if p in ("/api/desktop/activate", "/api/desktop/preferences"):
                desktop = getattr(self.server, "desktop", None)
                if not desktop:
                    raise Problem("当前实例没有桌面窗口。", 409)
                if p.endswith("/activate") and method == "POST":
                    desktop.activate(self.body())
                    return self.reply(202, {"ok": True})
                if p.endswith("/preferences") and method in ("GET", "PATCH"):
                    return self.reply(200, desktop.settings(self.body() if method == "PATCH" else None))
            if p == "/api/updates/check" and method == "POST":
                if self.body():
                    raise Problem("不接受自定义更新地址。")
                return self.reply(200, self.server.updater.check())
            if p == "/api/updates/install" and method == "POST":
                body = self.body()
                if set(body) != {"version"}:
                    raise Problem("请先检查并确认要安装的版本。")
                result = self.server.updater.install(body["version"], d)
                try:
                    self.reply(202, result)
                finally:
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            if p == "/api/open-switch" and method == "POST":
                self.body()
                open_switch()
                return self.reply(200, {"ok": True})
            if p == "/api/attachments/paste" and method == "POST":
                return self.reply(200, d.paste_files(self.body()))
            if p == "/api/check" and method == "POST":
                self.body()
                return self.reply(200, d.health(refresh=True))
            if p == "/api/models" and method == "POST":
                return self.reply(200, d.models(self.body()))
            m = re.fullmatch("/api/chats/" + UUID + "/context-usage", p)
            if m and method == "POST":
                return self.reply(200, d.context_usage(m[1], self.body()))
            if p == "/api/skills/catalog" and method == "POST":
                return self.reply(200, d.skills_catalog(self.body()))
            if p == "/api/preferences" and method == "GET":
                return self.reply(200, d.store.prefs())
            if p == "/api/preferences" and method == "PATCH":
                return self.reply(200, d.prefs(self.body()))
            if p == "/api/sidebar" and method == "GET":
                return self.reply(200, d.store.sidebar())
            if p == "/api/sidebar/view" and method == "GET":
                return self.reply(200, d.store.view())
            if p == "/api/sidebar/view" and method == "PATCH":
                return self.reply(200, d.store.set_view(self.body()))
            sort_group = re.fullmatch(r"/api/sidebar/order/(projects|chats)", p)
            if sort_group and method == "POST":
                d.store.reorder(sort_group[1], self.body())
                return self.reply(200, {"ok": True})
            if p == "/api/sidebar/search" and method == "GET":
                terms = parse_qs(u.query).get("q", [""])
                return self.reply(200, {"snippets": d.store.search(terms[0])})
            if p == "/api/sidebar/personal" and method == "PATCH":
                return self.reply(200, d.store.update_sidebar("personal", None, self.body()))
            sidebar_target = re.fullmatch(r"/api/sidebar/(projects|chats)/" + UUID, p)
            if sidebar_target and method == "PATCH":
                return self.reply(200, d.store.update_sidebar(*sidebar_target.groups(), self.body()))
            if p == '/api/quota' and method=='GET': return self.reply(200,d.quota.status())
            if p == '/api/quota/bind' and method=='POST': return self.reply(200,d.quota.bind(self.body(18000)))
            if p in ('/api/quota/portal','/api/quota/forget','/api/quota/refresh') and method=='POST':
                if self.body(): raise Problem('不接受其他网站或自定义参数。')
                if p.endswith('/portal'):
                    if not WIN: raise Problem('请在浏览器打开 PingCodes 官方订阅页。',412)
                    os.startfile(PORTAL); return self.reply(200,{'ok':True})
                return self.reply(200,d.quota.forget() if p.endswith('/forget') else d.quota.status(True))
            if p == '/api/projects/refresh-known' and method == 'POST':
                if self.body(): raise Problem('仅限已登记项目。')
                return self.reply(200,d.refresh_known_projects())
            m=re.fullmatch('/api/projects/'+UUID+'/refresh',p)
            if m and method=='POST':
                if self.body():raise Problem('只能刷新这个已登记的项目。')
                return self.reply(200,d.refresh_project(m[1]))
            m=re.fullmatch('/api/chats/'+UUID+'/terminal',p)
            if m and method=='GET':return self.reply(200,d.terminal_state(m[1]))
            if m and method=='POST':
                options = self.body(2000)
                with d.codex.lock(m[1]):
                    terminal = d.start_terminal(m[1], options)
                return self.reply(201, terminal)
            m=re.fullmatch('/api/chats/'+UUID+'/terminal/'+UUID+'/(poll|input|close|snapshot|send|interrupt|material)',p)
            if m and method=='POST':
                t = d.terminal_lease(m[1], m[2])
                op = m[3]
                data = self.body(MAX_TURN_BODY if op in ('material', 'send') else 100000)
                if op == 'snapshot' and type(data.get('after')) is int:
                    return self.reply(200, t.snapshot(data['after']))
                if op == 'send':
                    if data.get('text') == '/tasks' and not data.get('files'):
                        return self.reply(202, d.terminal_send(t, data))
                    return self.reply(202, d.conversation_turn(m[1], data))
                if op == 'interrupt':
                    t.interrupt(); return self.reply(200, {'ok': True})
                if op == 'material':
                    return self.reply(200, d.terminal_material(t, data))
                if m[3]=='poll' and set(data)=={'after'} and type(data['after'])==int and 0<=data['after']<=2**53:
                    return self.reply(200,t.poll(data['after']))
                if m[3]=='close' and not data:
                    with d.codex.lock(m[1]):
                        d.close_terminal(t, force=True)
                    return self.reply(200,{'ok':True})
                if m[3]=='input':
                    t.input(data);return self.reply(200,{'ok':True})
                raise Problem('终端操作无效。')
            if p == "/api/projects" and method == "GET":
                return self.reply(200, {"projects": d.store.projects()})
            if p == "/api/projects" and method == "POST":
                return self.reply(
                    201, d.add_project(self.body().get("path"))
                )
            if p == "/api/projects/pick" and method == "POST":
                body = self.body()
                return self.reply(200, d.pick_project(body.get("project")))
            m = re.fullmatch("/api/projects/" + UUID + "(/show)?", p)
            if m:
                if m[2] and method == "POST":
                    if self.body():
                        raise Problem("不接受自定义打开路径。")
                    d.show_project(m[1])
                    return self.reply(200, {"ok": True})
                if not m[2] and method == "PATCH":
                    body = self.body()
                    if set(body) != {"name"}:
                        raise Problem("项目设置无效。")
                    d.store.rename_project(m[1], body["name"])
                    return self.reply(200, {"ok": True})
                if not m[2] and method == "DELETE":
                    self.body()
                    d.store.remove_project(m[1])
                    return self.reply(200, {"ok": True})
            if p == "/api/chats" and method == "GET":
                return self.reply(200, {"chats": d.store.rows()})
            if p == "/api/chats" and method == "POST":
                body = self.body()
                project = body.get("project")
                return self.reply(201, {"id": d.store.create(project)})
            m = re.fullmatch("/api/chats/" + UUID, p)
            if m:
                cid = m[1]
                if method == "GET":
                    return self.reply(200, d.detail(cid))
                if method == "PATCH":
                    d.update_chat(cid, self.body())
                    return self.reply(200, {"ok": True})
                if method == "DELETE":
                    options = self.body()
                    if options not in ({}, {"stop": True}):
                        raise Problem("无效的删除请求。")
                    d.remove(cid, force=options.get("stop") is True)
                    return self.reply(200, {"ok": True})
            m = re.fullmatch("/api/chats/" + UUID + "/(fork|identity)", p)
            if m:
                if m[2] == "fork" and method == "POST":
                    return self.reply(201, {"id": d.fork(m[1], self.body())})
                if m[2] == "identity" and method == "GET":
                    return self.reply(200, d.store.identity(m[1]))
            m = re.fullmatch("/api/chats/" + UUID + "/images/(" + IMAGE_ID + "|local)", p)
            if m and method == "GET":
                options = (dict(source=parse_qs(u.query).get("src", [""])[0]) if m[2] == "local" else dict(digest=m[2]))
                return self.serve_image(d.preview_path(m[1], **options))
            m = re.fullmatch("/api/chats/" + UUID + "/messages/" + UUID + "/outputs/" + UUID + "/image", p)
            if m and method == "GET":
                return self.serve_image(d.preview_path(m[1], mid=m[2], output=m[3]))
            m = re.fullmatch("/api/chats/" + UUID + "/messages/" + UUID, p)
            if m and method == "GET":
                return self.reply(200, d.store.reference(m[1], m[2]))
            m = re.fullmatch("/api/chats/" + UUID + "/messages/" + UUID + "/outputs/" + UUID + "/(open|reveal)", p)
            if m and method == "POST":
                data = self.body()
                if set(data) - {"confirm"}:
                    raise Problem("输出文件请求无效。")
                d.open_output(*m.groups(), confirm=data.get("confirm") is True)
                return self.reply(200, {"ok": True})
            m = re.fullmatch("/api/chats/" + UUID + "/options", p)
            if m and method == "POST":
                return self.reply(200, d.live_option(m[1], self.body()))
            m = re.fullmatch("/api/chats/" + UUID + "/turn", p)
            if m and method == "POST":
                return self.reply(202, d.conversation_turn(m[1], self.body(MAX_TURN_BODY)))
            m = re.fullmatch("/api/runs/" + UUID + "/approval/" + UUID, p)
            if m and method == "POST":
                body = self.body()
                if "decision" not in body or set(body) - {"decision", "answers"}:
                    raise Problem("无效的工具权限答复。")
                d.approval(m[1], m[2], body["decision"], body.get("answers"))
                return self.reply(200, {"ok": True})
            if p == "/api/runs" and method == "GET":
                try:
                    after = int(parse_qs(u.query).get("after", ["-1"])[0])
                except ValueError:
                    raise Problem("版本无效。")
                return self.reply(200, d.run_index(after))
            m = re.fullmatch("/api/runs/" + UUID + "/background", p)
            if m and method == "POST":
                d.job(m[1]).stop_task(self.body().get("task"))
                return self.reply(202, {"ok": True})
            m = re.fullmatch("/api/runs/" + UUID + "(/stop)?", p)
            if m:
                j = d.job(m[1])
                if m[2] and method == "POST":
                    self.body()
                    j.stop("user")
                    return self.reply(200, {"ok": True})
                if not m[2] and method == "GET":
                    try:
                        after = int(parse_qs(u.query).get("after", ["-1"])[0])
                    except ValueError:
                        raise Problem("版本无效。")
                    return self.reply(200, j.snapshot(after))
            if p == "/api/quit" and method == "POST":
                options = self.body()
                if options and (set(options) != {"stop"} or options["stop"] is not True):
                    raise Problem("无效的退出请求。")
                with d.lock:
                    if d.has_activity() and not options:
                        raise Problem("仍有任务或终端在运行。", 409)
                    d.closing = True
                self.reply(200, {"ok": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            raise Problem("没有这个操作。", 404)
        files = {
            "/": "index.html",
            "/app.js": "app.js",
            "/app.css": "app.css",
            "/mark.svg": "mark.svg",
            "/frontstage.png": "frontstage.png",
            "/notices.txt": "notices.txt",
        }
        if method == "GET" and p in files:
            f = ASSETS / files[p]
            mime = {
                ".js": "text/javascript",
                ".css": "text/css",
                ".html": "text/html",
                ".svg": "image/svg+xml",
                ".png": "image/png",
                ".txt": "text/plain",
            }[f.suffix]
            return self.reply(200, f.read_bytes(), mime if mime.startswith("image/") else mime + "; charset=utf-8")
        if method == "GET" and KATEX_FONT.fullmatch(p):
            f = ASSETS / p[1:]
            if f.is_file():
                return self.reply(200, f.read_bytes(), "font/woff2")
        raise Problem("未找到页面。", 404)

    def handle_method(self):
        try:
            self.dispatch()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Problem as e:
            self.reply(e.status, {"error": str(e)})
        except Exception:
            self.reply(
                500, {"error": "工作台发生本地错误。请重新打开，历史不会被自动删除。"}
            )

    do_GET = do_POST = do_PATCH = do_DELETE = do_OPTIONS = handle_method


def native_notice(message, *, error=False):
    from ctypes import WinDLL, wintypes

    box = WinDLL("user32").MessageBoxW
    box.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
    box.restype = wintypes.INT
    foreground, topmost = 0x00010000, 0x00040000
    box(None, message, DISPLAY_NAME, foreground | topmost | (0x10 if error else 0x40))



def existing(roots, args, *, products):
    for _ in range(30):
        for root in roots:
            try:
                info = json.loads((root / "instance.json").read_text("utf-8"))
                if info.get("app") not in products or not 0 < int(info["port"]) < 65536 or not re.fullmatch(r"[A-Za-z0-9_-]{40,90}", info["key"]):
                    continue
                if args.no_browser or not WIN or activate_existing(info, args.action):
                    return True
            except (OSError, AttributeError, KeyError, ValueError, TypeError):
                pass
        time.sleep(0.2)
    return False


def main():
    if len(sys.argv)==3 and sys.argv[1]=='--frontstage-codex-mcp':
        from codex_mcp import serve
        return serve(sys.argv[2])
    parser = argparse.ArgumentParser(description="CC Frontstage · Claude Code CLI 工作台")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--action", choices=ACTIONS, default="open", help="打开已有窗口或执行桌面快捷操作")
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--finish-update", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--update-receipt", help=argparse.SUPPRESS)
    args = parser.parse_args()
    original = (args.data_dir or default_data_root()).resolve()
    launch_args = (['--no-browser'] if args.no_browser else []) + ['--data-dir', str(original)]
    if args.finish_update is not None:
        # The old process still owns the profile. Migrate only when the newly
        # installed app starts after it has exited, not in the staged helper.
        return finish_update(args.finish_update, original, launch_args)
    try:
        profile = choose_profile(args.data_dir)
    except ProfileBusy as busy:
        if existing(busy.roots, args, products={PRODUCT}):
            return 0
        if WIN and not args.no_browser:
            native_notice("请先从通知区退出旧版，再打开 CC Frontstage。已有对话会保留。")
        return 1
    with_profile_lock = profile.leases[0] if profile.fallback and profile.leases else None
    root = profile.root
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = with_profile_lock or instance_lock(root)
    marker = root / "instance.json"
    if lock is None:
        try:
            return 0 if existing((root,), args, products={PRODUCT}) else 1
        finally:
            profile.close()
    # A fallback restart should retry migration, not assume a partial new profile.
    launch_args = (['--no-browser'] if args.no_browser else []) + ['--data-dir', str(root)]
    try:
        marker.unlink(missing_ok=True)
        d = Desk(root, workspace=profile.workspace)
        d.profile_fallback = profile.fallback
        server = open_local_server(Server, Handler)
        server.desk = d
        d.codex.bind(server.server_port)
        server.updater = Updater(root, launch_args)
        server.token = secrets.token_urlsafe(36)
        server.touched = time.monotonic()
        desktop = None
        if not args.no_browser:
            if not WIN:
                raise RuntimeError("桌面窗口需要 Windows；无窗口服务请使用 --no-browser。")
            try:
                desktop = Desktop(d, default_data_root().resolve(), args.action)
            except OSError:
                d.shutdown(); server.server_close(); d.store.close()
                native_notice("无法加载桌面组件。便携版请重新下载；源码版请先运行 scripts/build-desktop.ps1。", error=True)
                return 1
        server.desktop = desktop
        if desktop:
            d.on_task_finished = desktop.task_finished
        info = {"desktop": bool(desktop), "pid": os.getpid(), "port": server.server_port, "key": server.token, "app": PRODUCT}
        temp = root / "instance.tmp"
        temp.write_text(json.dumps(info), "ascii")
        if not WIN:
            os.chmod(temp, 0o600)
        temp.replace(marker)

        if args.update_receipt or not args.no_browser and root == default_data_root():
            refresh_legacy_install()

        def idle():
            while not d.closing:
                time.sleep(30)
                with d.lock:
                    if time.monotonic() - server.touched > 15 * 60 and not d.has_activity() and not d.codex.db.tracks():
                        d.closing = True
                    else:
                        continue
                server.shutdown()
                return

        try:
            if desktop:
                def serve():
                    try:
                        server.serve_forever(0.15)
                    finally:
                        desktop.post(8)
                http = threading.Thread(target=serve, name="InkHarbor-loopback", daemon=True)
                http.start()
                try:
                    result = desktop.run(server, lambda: acknowledge(args.update_receipt))
                finally:
                    server.shutdown()
                    http.join()
                if result and not args.update_receipt:
                    native_notice("桌面视图未能启动。请安装或修复 Microsoft Edge WebView2 Evergreen x64 运行时，并检查本机数据目录可写。不会自动打开浏览器。", error=True)
                return result
            acknowledge(args.update_receipt)
            threading.Thread(target=idle, daemon=True).start()
            server.serve_forever(0.2)
        finally:
            d.shutdown()
            server.server_close()
            d.store.close()
    finally:
        marker.unlink(missing_ok=True)
        if lock is not with_profile_lock:
            lock.close()
        profile.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        pass
    except Exception:
        if "--finish-update" in sys.argv or "--update-receipt" in sys.argv:
            sys.exit(1)
        if WIN and getattr(sys, "frozen", False):
            native_notice(
                "启动失败。请检查本机用户目录是否可写，以及安全软件是否阻止启动。",
                error=True,
            )
        else:
            raise
