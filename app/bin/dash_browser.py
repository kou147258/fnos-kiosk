#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fnOS 浏览器屏 —— headless Chromium 驱动（纯标准库 WebSocket + CDP）。

不依赖 websocket-client / websocketpp 等第三方库：直接按 RFC 6455 手写
WebSocket 帧的拆装（client→server 必须 mask，server→client 不 mask）。
这样和 fnos-dashboard 的 zero-dep 哲学保持一致。

使用流程：
    b = Browser(window=(W, H), port=9222)
    b.start()                  # spawn chromium --headless=new --remote-debugging-port=9222 ...
    b.connect()                # GET /json/version → 拿到 webSocketDebuggerUrl
    b.navigate(url, wait="load")
    png_b64 = b.screenshot()   # Page.captureScreenshot → base64 PNG
    b.close()

注意：本模块只关心 Chromium 子进程 + 一条 WebSocket；fb_render 自己负责
截图解码 / 缩放 / 写 fb0。
"""

import base64
import hashlib
import json
import os
import secrets
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from urllib.request import urlopen


# ---- WebSocket frame 编解码（RFC 6455）----
WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
WS_OP_CONT = 0x0
WS_OP_TEXT = 0x1
WS_OP_BIN = 0x2
WS_OP_CLOSE = 0x8
WS_OP_PING = 0x9
WS_OP_PONG = 0xA


def _ws_send_mask():
    # 4 字节 mask key
    return secrets.token_bytes(4)


def _ws_frame(payload, opcode=WS_OP_BIN):
    """客户端 frame（必须 masked）。"""
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    mask = _ws_send_mask()
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    header = bytearray()
    header.append(0x80 | (opcode & 0x0F))  # FIN=1
    ln = len(payload)
    if ln < 126:
        header.append(0x80 | ln)            # MASK=1
    elif ln < (1 << 16):
        header.append(0x80 | 126)
        header.extend(struct.pack(">H", ln))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack(">Q", ln))
    header.extend(mask)
    header.extend(masked)
    return bytes(header)


def _ws_parse_header(buf):
    """从累计 buffer 里尝试解析一个 server→client frame header，返回 (header_len, payload_len, opcode)。"""
    if len(buf) < 2:
        return None
    b1, b2 = buf[0], buf[1]
    opcode = b1 & 0x0F
    masked = b2 & 0x80
    ln = b2 & 0x7F
    if ln < 126:
        header_len = 2
        payload_len = ln
    elif ln == 126:
        if len(buf) < 4:
            return None
        payload_len = struct.unpack(">H", buf[2:4])[0]
        header_len = 4
    else:
        if len(buf) < 10:
            return None
        payload_len = struct.unpack(">Q", buf[2:10])[0]
        header_len = 10
    if masked:
        if len(buf) < header_len + 4:
            return None
        header_len += 4
    return header_len, payload_len, opcode


class WSError(Exception):
    pass


class WSClient:
    """最小 WebSocket 客户端（仅做 RFC 6455 必需的子集）。"""

    def __init__(self, sock):
        self.s = sock
        self.s.settimeout(30)
        self._buf = bytearray()
        self._lock = threading.Lock()

    @classmethod
    def connect(cls, host, port, path):
        """完成 HTTP Upgrade 握手，返回 WSClient。"""
        sock = socket.create_connection((host, port), timeout=10)
        key_bytes = base64.b64encode(secrets.token_bytes(16))
        key_str = key_bytes.decode("ascii")
        req = (
            "GET %s HTTP/1.1\r\n"
            "Host: %s:%d\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Key: %s\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        ) % (path, host, port, key_str)
        sock.sendall(req.encode("ascii"))
        # 读响应头
        sock.settimeout(10)
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(4096)
            if not chunk:
                raise WSError("WebSocket 握手失败（连接关闭）")
            data += chunk
            if len(data) > 65536:
                raise WSError("WebSocket 握手响应过大")
        head, rest = data.split(b"\r\n\r\n", 1)
        status_line = head.split(b"\r\n", 1)[0].decode("ascii", "replace")
        if "101" not in status_line:
            raise WSError("WebSocket 握手失败：%s" % status_line)
        # 校验 Sec-WebSocket-Accept
        accept = None
        for line in head.split(b"\r\n")[1:]:
            k, _, v = line.partition(b":")
            if k.strip().lower() == b"sec-websocket-accept":
                accept = v.strip()
                break
        # 关键修复：key 已是 bytes，直接相加；str + bytes 会报 TypeError
        expect = hashlib.sha1(key_bytes + WS_GUID).digest()
        if accept != base64.b64encode(expect):
            raise WSError("Sec-WebSocket-Accept 不匹配")
        cli = cls(sock)
        if rest:
            cli._buf.extend(rest)
        return cli

    def send_text(self, text, timeout=30):
        """发送一帧，**带写超时**。

        v0.1.62：原来直接 `sendall()`。Chromium 半死不活时（进程还在、但不读数据），
        TCP 发送缓冲填满 → `sendall()` **永久阻塞** → fb_render 的主线程就卡死在这里，
        而 watchdog 只看 pid 是否存活，拉不起来它 → 屏幕一直冻着。

        2026-12-19 实测（这台 NAS）：
          - 21:57:31 Chromium 起来 → 00:08:43 被 D-Bus 断开 FATAL abort 掉
          - fb.log 从 00:08 到 07:48 **一行都没再写**（fb_render 卡死，不是退出）
          - 期间既没有新 Chromium 启动记录，也没有 watchdog 拉起记录
          - 直到 07:42 NAS 重启才恢复

        改成 select() 等可写 + 截止时间：超时抛 WSError，让上层判定 Chromium 挂了
        并重建，而不是把整个渲染进程焊死。
        """
        frame = _ws_frame(text, WS_OP_TEXT)
        deadline = time.time() + float(timeout)
        with self._lock:
            view = memoryview(frame)
            while len(view):
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise WSError("WebSocket 发送超时（%ds）" % int(timeout))
                try:
                    _, writable, _ = select.select([], [self.s], [], remaining)
                except (OSError, ValueError) as e:
                    raise WSError("WebSocket select 失败: %r" % e)
                if not writable:
                    raise WSError("WebSocket 发送超时（%ds）" % int(timeout))
                try:
                    sent = self.s.send(view)
                except OSError as e:
                    raise WSError("WebSocket 发送失败: %r" % e)
                if sent <= 0:
                    raise WSError("WebSocket 发送失败：对端已关闭")
                view = view[sent:]

    def _recv_exact(self, n):
        while len(self._buf) < n:
            chunk = self.s.recv(65536)
            if not chunk:
                raise WSError("WebSocket 连接关闭")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _recv_frame(self):
        # 读 header
        while True:
            hdr = _ws_parse_header(bytes(self._buf))
            if hdr is not None:
                break
            chunk = self.s.recv(4096)
            if not chunk:
                raise WSError("WebSocket 连接关闭（header）")
            self._buf.extend(chunk)
        header_len, payload_len, opcode = hdr
        # header 可能还在 buffer 边缘：累计到足够
        while len(self._buf) < header_len + payload_len:
            chunk = self.s.recv(65536)
            if not chunk:
                raise WSError("WebSocket 连接关闭（payload）")
            self._buf.extend(chunk)
        payload = bytes(self._buf[header_len:header_len + payload_len])
        del self._buf[:header_len + payload_len]
        # 控制帧：pong/close 直接忽略（足够简单；我们不开 keepalive）
        if opcode == WS_OP_CLOSE:
            raise WSError("WebSocket 服务端关闭")
        if opcode in (WS_OP_PING, WS_OP_PONG):
            return self._recv_frame()
        return payload

    def recv_text(self):
        return self._recv_frame().decode("utf-8", "replace")

    def close(self):
        try:
            self.s.sendall(_ws_frame(b"", WS_OP_CLOSE))
        except OSError:
            pass
        try:
            self.s.close()
        except OSError:
            pass


def find_chromium(custom_path=""):
    """按 custom_path → 常见安装路径 → PATH 顺序查找 Chromium。
    返回值：（exe_path, info_dict）；找不到时 exe_path 为空，info_dict 含诊断信息。"""
    info = {"checked": [], "found": "", "errors": []}
    candidates = []
    if custom_path:
        candidates.append(custom_path)
    candidates += [
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/usr/bin/google-chrome",
        "/snap/bin/chromium",
        "/usr/bin/chromium-snapper",
    ]
    which = shutil.which("chromium") or shutil.which("chromium-browser")
    if which:
        candidates.append(which)
    info["checked"] = candidates
    for c in candidates:
        if not os.path.exists(c):
            info["errors"].append("%s: 不存在" % c)
            continue
        if not os.path.isfile(c):
            info["errors"].append("%s: 不是文件" % c)
            continue
        if not os.access(c, os.X_OK):
            info["errors"].append("%s: 当前进程无执行权限" % c)
            continue
        info["found"] = c
        return c, info
    return "", info


def find_chromium_simple(custom_path=""):
    """只返回路径字符串的便捷包装（向后兼容）。"""
    path, _ = find_chromium(custom_path)
    return path


def _rotate_log_file(path, max_bytes=8 * 1024 * 1024, keep_bytes=1024 * 1024):
    """把超限的日志文件截断为「标记 + 尾部 keep_bytes」。

    v0.1.62：fb_chromium.log 实测 3 个月长到 **48MB** —— 99% 是
    「SSL handshake failed … net_error -101」噪声（每 30 秒页面轮转 2 条，
    共 242658 条），不是崩溃。不轮转的话一年就是 180MB。
    """
    try:
        if not path or not os.path.exists(path):
            return False
        if os.path.getsize(path) <= max_bytes:
            return False
        with open(path, "rb") as f:
            f.seek(-keep_bytes, os.SEEK_END)
            tail = f.read()
        with open(path, "wb") as f:
            f.write(b"=== fb_chromium.log truncated by fnos-kiosk ===\n")
            f.write(tail)
        return True
    except OSError:
        return False


class ChromiumLogSink:
    """Chromium stderr 的受限日志写入器（v0.1.63）。

    以前把 Chromium 的 stdout/stderr 直接重定向到 fb_chromium.log：
    - 只在 start() 时轮转一次，长时间不重启（比如一个月没崩）仍会一路涨；
    - 运行期也不能直接截断——Chromium 的 fd 偏移还停在旧位置，后续写入
      会留下大段空洞。
    现在由本进程用管道接管子进程输出，后台线程按行写入文件，超过上限时
    保留尾部轮转；读线程永远只管排空管道，写盘失败也不会让它停下
    （否则管道写满会把 Chromium 卡死）。
    """

    def __init__(self, path, max_bytes=8 * 1024 * 1024, keep_bytes=1024 * 1024):
        self.path = path
        self.max_bytes = int(max_bytes)
        self.keep_bytes = int(keep_bytes)
        self._lock = threading.Lock()
        self._f = None
        self._size = 0
        self._pipe = None
        self._thread = None
        self._stop = False

    def start(self, pipe):
        self._pipe = pipe
        self._open_append(rotate_first=True)
        self._thread = threading.Thread(target=self._drain, daemon=True)
        self._thread.start()

    def _open_append(self, rotate_first=False):
        if rotate_first:
            _rotate_log_file(self.path, self.max_bytes, self.keep_bytes)
        try:
            self._f = open(self.path, "ab")
            self._size = os.path.getsize(self.path)
        except OSError:
            self._f = None

    def _drain(self):
        pipe = self._pipe
        while not self._stop:
            try:
                chunk = pipe.readline()
            except Exception:
                break
            if not chunk:
                break
            self.write(chunk)
        try:
            pipe.close()
        except Exception:
            pass

    def write(self, data):
        """写一段日志（线程安全）。超过上限时轮转为「标记 + 尾部」。"""
        if not data:
            return
        with self._lock:
            if self._f is None:
                return
            try:
                self._f.write(data)
                self._f.flush()
                self._size += len(data)
            except OSError:
                return
            if self._size > self.max_bytes:
                try:
                    self._f.close()
                except OSError:
                    pass
                self._f = None
                self._open_append(rotate_first=True)

    def stop(self):
        """停止读线程并关闭文件。"""
        self._stop = True
        # 关闭读端让阻塞中的 readline 退出（子进程应已先终止）
        pipe, self._pipe = self._pipe, None
        if pipe is not None:
            try:
                pipe.close()
            except Exception:
                pass
        th, self._thread = self._thread, None
        if th is not None and th.is_alive():
            try:
                th.join(timeout=1.0)
            except RuntimeError:
                pass
        with self._lock:
            if self._f is not None:
                try:
                    self._f.close()
                except OSError:
                    pass
                self._f = None


class Browser:
    """headless Chromium 生命周期管理 + 一条 CDP WebSocket。"""

    def __init__(self, window=(1920, 1080), port=9222,
                 chromium_path="", scale=1.0, timeout=30, hide_cursor=True,
                 user_data_dir=""):
        self.window = tuple(int(x) for x in window)
        self.port = int(port)
        self.chromium_path = chromium_path
        self.scale = float(scale)
        self.timeout = float(timeout)
        self.hide_cursor = bool(hide_cursor)
        # 持久 profile：cookies/localStorage/IndexedDB/Service Worker 都留存在这里。
        # 留空则用 /tmp 临时目录，每次重启登录态丢失（不推荐）。
        self.user_data_dir = user_data_dir or ""
        self.proc = None
        self.ws = None
        self._msg_id = 0
        self._pending = {}            # id -> threading.Event, result
        self._events = []             # 累积 CDP 事件（Page.loadEventFired 等）
        self._lock = threading.Lock()
        self._reader_th = None
        self._stderr_tail = []        # 简易诊断
        self._ws_url = ""
        self._kiosk_css_id = None     # Page.addScriptToEvaluateOnNewDocument 返回的 identifier（用于 set_kiosk_css 替换）
        # v0.1.62：CDP 链路被判死的标记。发送超时/失败说明 Chromium 已经不响应了，
        # 这时进程可能还在（pid 存活），但已经没法再用了。置位后 alive() 返回
        # False，fb_render 主循环就会走「Chromium 重建」分支原地换一个新的。
        self._dead = False
        # v0.1.63：Chromium 日志由本进程管道接管（见 ChromiumLogSink）
        self._log_sink = None

    # ---- 视口钳制（v0.1.60）----
    def set_viewport(self, width, height, dpr=1.0):
        """通过 CDP Emulation.setDeviceMetricsOverride 显式告诉 chromium
        「inner viewport 就是 N×M，DPR=X」——绕开 headless=new 的
        auto-detect DPR 偷走 viewport 宽度的坑。

        注意：Emulation 域需要在 Page.enable 之后才能用，所以调用时机是
        Browser.connect() 之后、首次 navigate() 之前。
        """
        try:
            self.call("Emulation.setDeviceMetricsOverride", {
                "width": int(width),
                "height": int(height),
                "deviceScaleFactor": float(dpr),
                "mobile": False,
                "screenWidth": int(width),
                "screenHeight": int(height),
            }, timeout=5)
            return True
        except Exception:
            return False

    # ---- 启动 ----
    def _match_stale_chromium(self, cmd):
        """判断一条 /proc/<pid>/cmdline 是不是「占着本实例资源的旧 Chromium」。

        拆出来是为了能在没有 /proc 的机器上直接单测（Windows）。
        """
        if "chromium" not in cmd and "chrome" not in cmd:
            return False
        if ("--remote-debugging-port=%d" % self.port) in cmd:
            return True
        if self.user_data_dir and self.user_data_dir in cmd:
            return True
        return False

    def _kill_stale_chromium(self):
        """杀掉占着本实例 CDP 端口 / 复用同一 profile 的旧 Chromium。

        v0.1.62：旧实例「死而不僵」（进程还在、端口还占着）时，新实例 bind
        不到 9303 → /json/version 永远不可达 → 20s 超时 → 无限重试，
        而 fb_render 自己也会跟着退出、被 watchdog 反复拉起（放大成重启风暴）。

        只匹配「--remote-debugging-port=<本实例端口>」或「用了同一个
        --user-data-dir」的进程，不会误伤别的 Chromium。
        """
        killed = []
        me = os.getpid()
        try:
            names = os.listdir("/proc")
        except OSError:
            return killed
        for name in names:
            if not name.isdigit():
                continue
            pid = int(name)
            if pid == me:
                continue
            try:
                with open("/proc/%d/cmdline" % pid, "rb") as f:
                    cmd = f.read().decode("utf-8", "replace").replace("\x00", " ")
            except OSError:
                continue
            if not self._match_stale_chromium(cmd):
                continue
            try:
                os.kill(pid, signal.SIGTERM)
                killed.append(pid)
            except OSError:
                pass
        if not killed:
            return killed
        deadline = time.time() + 5
        while time.time() < deadline:
            alive = []
            for pid in killed:
                try:
                    os.kill(pid, 0)
                    alive.append(pid)
                except OSError:
                    pass
            killed = alive
            if not killed:
                break
            time.sleep(0.2)
        for pid in killed:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        return killed

    @staticmethod
    def _rotate_log(path, max_bytes=8 * 1024 * 1024, keep_bytes=1024 * 1024):
        """Chromium stderr 日志轮转：超限时截断并保留尾部（v0.1.62 接口保留）。"""
        return _rotate_log_file(path, max_bytes, keep_bytes)

    def _child_env(self):
        """构造 Chromium 子进程的环境变量。

        v0.1.62 两处关键修正（都来自 2026-12-19 这台 NAS 的实测日志）：

        1. **关掉 D-Bus**：fnOS 上没有可用的 D-Bus
           （fb_chromium.log 里 3799 条「Failed to connect to the bus …
           /run/dbus/system_bus_socket: Connection refused」）。
           Chromium 一旦发现 D-Bus 连接断开就直接 FATAL abort：
             FATAL:dbus/bus.cc:1245] D-Bus connection was disconnected. Aborting.
           3 个月里 abort 了 124 次，最后一次 12-19 00:08 正是那次卡死的导火索。
           Chromium 支持 `DBUS_SESSION_BUS_ADDRESS=disabled:` 直接不走 D-Bus。

        2. **HOME 指到可写目录**：/home/fnoskiosk 不存在 → 每次启动都刷
           「unable to create directory '/home/fnoskiosk/.cache/dconf':
           Permission denied」。
        """
        env = dict(os.environ)
        env["DBUS_SESSION_BUS_ADDRESS"] = "disabled:"
        if self.user_data_dir:
            home = os.path.dirname(os.path.abspath(self.user_data_dir))
            if home and os.path.isdir(home) and os.access(home, os.W_OK):
                env["HOME"] = home
        return env

    def start(self, log_path=None):
        # v0.1.62：重新起一个 Chromium = 之前的判死作废
        self._dead = False
        # v0.1.63：若上一次日志管道还没收尾，先关掉，避免 fd 泄漏
        old_sink, self._log_sink = self._log_sink, None
        if old_sink is not None:
            try:
                old_sink.stop()
            except Exception:
                pass
        exe, finfo = find_chromium(self.chromium_path)
        if not exe:
            raise RuntimeError(
                "未找到 chromium/chromium-browser；"
                "检查路径：" + ", ".join(finfo["checked"]) + "；"
                "错误：" + " | ".join(finfo["errors"][:5]) +
                "。请 sudo apt install -y chromium 或在设置中指定 browser_path")
        args = [
            exe,
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--hide-scrollbars",
            "--disable-features=Translate,BackForwardCache,PaintHolding",
            "--mute-audio",
            "--autoplay-policy=no-user-gesture-required",  # 让视频/音频无需用户手势自动播放
            "--disable-extensions",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-default-apps",
            "--metrics-recording-only",
            "--noerrdialogs",                  # 无错误弹窗
            "--disable-session-crashed-bubble", # 无「恢复会话」气泡
            "--disable-popup-blocking",        # 允许弹窗（很多页面依赖）
            "--disable-pinch",                 # 禁用手势缩放（防误触）
            "--overscroll-history-navigation=0", # 禁用手势前进后退
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
        ]
        if self.hide_cursor:
            args.append("--hide-cursor")
        # v0.1.60: 强制 device-pixel-ratio，**不依赖 self.scale 是否非 1.0**。
        # 之前只在 self.scale != 1.0 时才传，但 chromium `--headless=new` 默认会
        # auto-detect 系统 DPR（这台 NAS 探测到 1.25），导致 inner viewport 缩成
        # window-size / DPR。比方说 window-size=1280×720 实际上 inner CSS 视口
        # 只有 1024×576，dashboard `auto-fit, minmax(340px, 1fr)` 就在 1024 上
        # 退化成 2 列（fb0 上看到 4 张卡的根因）。
        # 强制 1.0（如果用户显式设了 browser_scale != 1.0，按用户值走）保证 inner
        # viewport 就是 window-size，不被 auto-detect 偷掉。
        _force_dpr = float(self.scale) if float(self.scale) > 0 else 1.0
        args.append("--force-device-scale-factor=%.3f" % _force_dpr)
        if self.user_data_dir:
            args.append("--user-data-dir=%s" % self.user_data_dir)
            # 让密码管理器、autofill 等都持久化（即便没显式调用）
            args.append("--enable-features=PasswordManagerEnableFaviconService")
        args += [
            "--window-size=%d,%d" % self.window,
            "--remote-debugging-port=%d" % self.port,
            "--remote-debugging-address=127.0.0.1",
            "about:blank",
        ]
        # v0.1.63：日志统一由 ChromiumLogSink 通过管道写入（单一写者、可在
        # 运行期安全轮转）。以前这里先 open 一次又丢掉（泄漏 fd），随后
        # 重开；且运行期无法轮转。
        log_target = log_path or os.environ.get("KIOSK_CHROMIUM_LOG") or ""
        sink = None
        if log_target:
            sink = ChromiumLogSink(log_target)
            child_stdout = subprocess.PIPE
            child_stderr = subprocess.STDOUT
        else:
            child_stdout = subprocess.DEVNULL
            child_stderr = subprocess.DEVNULL
        # 清理 stale SingletonLock：上一次 Chromium 崩溃时可能没释放锁，
        # 导致下次启动失败（exit=21 或 singleton lock 错）
        for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            try:
                os.remove(os.path.join(self.user_data_dir, lock_name))
            except OSError:
                pass
        # v0.1.62：先清掉占着本实例 CDP 端口 / 复用同一 profile 的旧 Chromium。
        # 旧实例「死而不僵」时新实例 bind 不到端口 → /json/version 永远拿不到 →
        # 20s 超时 → 无限重试（2026-12-19 实测：fb.log 连续 13 次
        # 「Chromium 启动超时（20s 内 /json/version 不可达）」；
        #  fb_chromium.log 里 214 次 bind() failed: Address already in use）。
        self._kill_stale_chromium()
        env = self._child_env()
        try:
            self.proc = subprocess.Popen(
                args, stdin=subprocess.DEVNULL,
                stdout=child_stdout, stderr=child_stderr,
                env=env, start_new_session=True)
        except Exception:
            if sink is not None:
                sink.stop()
            raise
        self._log_sink = sink
        if sink is not None and self.proc.stdout is not None:
            sink.start(self.proc.stdout)
        # 等待 /json/version 可访问
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                urlopen("http://127.0.0.1:%d/json/version" % self.port, timeout=2).read()
                return
            except Exception:
                if self.proc.poll() is not None:
                    raise RuntimeError("Chromium 启动失败（exit=%s）" % self.proc.returncode)
                time.sleep(0.3)
        self.close()
        raise RuntimeError("Chromium 启动超时（20s 内 /json/version 不可达）")

    # ---- WebSocket ----
    def connect(self, retries=5):
        """连接到 *page target* 的 WebSocket（不是 browser endpoint）。

        /json/version 返回的是 browser-level endpoint（无 Page.* 域）；
        /json 返回 target 列表，要挑 type=='page' 的来连，
        Page.enable / Page.navigate 等方法才可用。
        """
        last = None
        for _ in range(retries):
            try:
                resp = urlopen("http://127.0.0.1:%d/json" % self.port,
                               timeout=5).read()
                targets = json.loads(resp.decode("utf-8", "replace"))
                if not isinstance(targets, list) or not targets:
                    raise RuntimeError("CDP /json 返回空列表")
                # 优先选 type=='page' 的；about:blank 那条最稳
                page_target = None
                for t in targets:
                    if t.get("type") == "page":
                        page_target = t
                        break
                if page_target is None:
                    page_target = targets[0]
                self._ws_url = page_target.get("webSocketDebuggerUrl", "")
                if not self._ws_url:
                    raise RuntimeError("CDP page target 缺少 webSocketDebuggerUrl")
                if self._ws_url.startswith("ws://"):
                    rest = self._ws_url[5:]
                elif self._ws_url.startswith("ws+unix://"):
                    raise RuntimeError("暂不支持 unix socket transport")
                else:
                    raise RuntimeError("未知的 WebSocket URL 协议: %s"
                                       % self._ws_url[:16])
                host_port, _, path = rest.partition("/")
                host, _, port = host_port.partition(":")
                self.ws = WSClient.connect(host, int(port or 9222),
                                           "/" + path)
                self._reader_th = threading.Thread(target=self._reader,
                                                   daemon=True)
                self._reader_th.start()
                # 启用 Page 域（page target 上 Page.* 才存在）
                self.call("Page.enable", timeout=5)
                return
            except Exception as e:
                last = e
                time.sleep(0.5)
        raise RuntimeError("连接 Chromium CDP 失败：%r" % last)

    def close(self):
        if self.ws is not None:
            try:
                self.ws.close()
            except Exception:
                pass
            self.ws = None
        if self.proc is not None:
            try:
                if self.proc.poll() is None:
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
            except Exception:
                pass
            self.proc = None
        # v0.1.63：子进程结束后再停日志线程/关文件
        sink, self._log_sink = self._log_sink, None
        if sink is not None:
            try:
                sink.stop()
            except Exception:
                pass

    def _reader(self):
        try:
            while self.ws is not None:
                msg = self.ws.recv_text()
                try:
                    obj = json.loads(msg)
                except ValueError:
                    continue
                if "id" in obj:
                    ev, result = self._pending.pop(obj["id"], (None, None))
                    if ev is not None:
                        if "error" in obj:
                            result.append(("err", obj["error"]))
                        else:
                            result.append(("ok", obj.get("result")))
                        ev.set()
                else:
                    # 事件
                    with self._lock:
                        self._events.append(obj)
                        if len(self._events) > 256:
                            del self._events[:128]
        except Exception:
            self.ws = None

    def call(self, method, params=None, timeout=30):
        with self._lock:
            self._msg_id += 1
            mid = self._msg_id
            ev = threading.Event()
            result = []
            self._pending[mid] = (ev, result)
        payload = {"id": mid, "method": method}
        if params:
            payload["params"] = params
        try:
            self.ws.send_text(json.dumps(payload, ensure_ascii=False))
        except WSError:
            # v0.1.62：发送超时（Chromium 半死，TCP 缓冲写不进去）→ 整条 CDP 链路
            # 已经不可信了。标记 _dead，让 alive() 返回 False，主循环重建 Chromium。
            # 不标记的话就只是每帧报一次错，屏幕会一直停在错误屏上。
            self._dead = True
            raise
        if not ev.wait(timeout=timeout):
            with self._lock:
                self._pending.pop(mid, None)
            raise RuntimeError("CDP 调用超时：%s" % method)
        kind, value = result[0]
        if kind == "err":
            raise RuntimeError("CDP 调用失败 %s: %s" % (method, value))
        return value

    def drain_events(self, method=None, timeout=0.3):
        """取走符合 method 的事件；其他放回队尾（粗略实现但够用）。"""
        out, keep = [], []
        with self._lock:
            evs = self._events
            self._events = []
        for e in evs:
            if method is None or e.get("method") == method:
                out.append(e)
            else:
                keep.append(e)
        with self._lock:
            self._events.extend(keep)
        return out

    def wait_event(self, method, timeout=20):
        """阻塞等到指定 method 的事件出现。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            evs = self.drain_events(method=method)
            if evs:
                return evs[0]
            time.sleep(0.05)
        raise RuntimeError("等待 CDP 事件超时：%s" % method)

    # ---- 高层动作 ----
    def navigate(self, url, wait="load", timeout=None):
        """Page.navigate + 等待 Page.loadEventFired（或 domContentEventFired）。"""
        timeout = timeout or self.timeout
        # 先丢掉积压事件（避免读到上一次的 load）
        with self._lock:
            self._events = []
        try:
            self.call("Page.navigate", {"url": url}, timeout=10)
        except RuntimeError as e:
            # 某些 about:blank 导航会立刻报 "Cannot navigate to a URL"
            # 这是已知行为，吞掉即可
            msg = str(e)
            if "Cannot navigate" in msg or "-32000" in msg:
                pass
            else:
                raise
        if wait == "dom":
            self.wait_event("Page.domContentEventFired", timeout=timeout)
        else:
            self.wait_event("Page.loadEventFired", timeout=timeout)

    def screenshot(self, format="png"):
        """返回 base64 字符串。"""
        r = self.call("Page.captureScreenshot",
                      {"format": format, "captureBeyondViewport": False},
                      timeout=15)
        return r.get("data", "")

    def reload(self, timeout=None):
        timeout = timeout or self.timeout
        with self._lock:
            self._events = []
        self.call("Page.reload", {"ignoreCache": True}, timeout=10)
        self.wait_event("Page.loadEventFired", timeout=timeout)

    def set_kiosk_css(self, css, user_zoom=1.0):
        """注册/替换一个会在每个新文档加载时自动注入的 CSS 段。

        用于强制让 URL 页面去除默认 body margin、固定宽度子元素等，让它们
        在 1024×768 viewport 里尽量铺满。

        v0.1.53: 增加 user_zoom 参数 —— 通过 window.__kioskUserZoom 注入到页面，
        让 auto-fit JS 知道用户设置页的「页面缩放」值，只缩放 dashboard 内容
        （不缩 viewport）。这样 100% 就是 dashboard 内容原始大小，200% 就是 2 倍。

        实现：调用 Page.addScriptToEvaluateOnNewDocument，注入的脚本会在
        每次新建文档（包括同 tab 内的 Page.navigate、Page.reload、history
        导航）时自动跑一遍。同一份脚本可被多次注册，因此每次调用先移除
        上一次的 identifier（_kiosk_css_id）再注册新的，避免 <style>
        元素在每次刷新后越来越多。

        css 为空字符串：移除已注册的脚本（恢复页面原始样式）。
        """
        # 先移除旧的
        if self._kiosk_css_id:
            try:
                self.call("Page.removeScriptToEvaluateOnNewDocument",
                          {"identifier": self._kiosk_css_id}, timeout=3)
            except Exception:
                # 移除失败（脚本可能已失效）忽略即可
                pass
            self._kiosk_css_id = None
        if not css:
            return
        # v0.1.53: user_zoom 注入到 window.__kioskUserZoom，让 auto-fit JS 读取
        try:
            uz = float(user_zoom)
            if uz <= 0:
                uz = 1.0
        except (TypeError, ValueError):
            uz = 1.0
        # 注入脚本：把 <style id="__kiosk_injected_css"> 塞到 head。
        # 用 DOMContentLoaded 包裹是因为脚本会在 DOM 构造前运行；
        # 如果 document 已加载完成（about:blank → 直接 navigate 路径）
        # 也直接 inject。
        # v0.1.40: 同时注入 auto-fit JS —— 检测页面内容自然尺寸，若超出 viewport
        # 则用 documentElement.style.zoom 自动缩放（不超出时 scale=1，无影响）。
        # 这解决了"dashboard 给 1280+ 宽设计、Chromium viewport 只有 1024×768 时
        # 右边和下边的卡片看不到"的问题（overflow:hidden 也让用户滚动不了）。
        css_json = json.dumps(css)
        # v0.1.53: 用户可调 zoom 通过 window.__kioskUserZoom 传给 auto-fit JS
        user_zoom_json = json.dumps(uz)
        js_src = (
            # v0.1.53: 先注入用户 zoom 值到 window（auto-fit JS 在下面读取）
            "window.__kioskUserZoom=" + user_zoom_json + ";"
            "(function(){"
            "function __kioskInject(){"
            "  try{"
            "    var old=document.getElementById('__kiosk_injected_css');"
            "    if(old&&old.parentNode)old.parentNode.removeChild(old);"
            "    var s=document.createElement('style');"
            "    s.id='__kiosk_injected_css';"
            "    s.textContent=" + css_json + ";"
            "    (document.head||document.documentElement).appendChild(s);"
            "  }catch(e){}"
            "}"
            "if(document.readyState==='loading'){"
            "  document.addEventListener('DOMContentLoaded',__kioskInject);"
            "}else{"
            "  __kioskInject();"
            "}"
            "})();"
            # DOMContentLoaded 之后再触发一次，处理 SPA / 框架动态替换 head 的情况
            "(function(){"
            "  function __kioskReapply(){"
            "    try{"
            "      if(!document.getElementById('__kiosk_injected_css')){"
            "        var css=" + css_json + ";"
            "        var s=document.createElement('style');"
            "        s.id='__kiosk_injected_css';"
            "        s.textContent=css;"
            "        (document.head||document.documentElement).appendChild(s);"
            "      }"
            "    }catch(e){}"
            "  }"
            "  document.addEventListener('DOMContentLoaded',function(){"
            "    setTimeout(__kioskReapply,100);"
            "    setTimeout(__kioskReapply,500);"
            "  });"
            "  window.addEventListener('load',function(){"
            "    setTimeout(__kioskReapply,100);"
            "  });"
            "})();"
            # v0.1.54: 取消自动 fit，只应用用户 zoom（dashboard 内容缩放）。
            # v0.1.57 修复 CSS zoom reflow bug：之前 `root.style.zoom=userZoom` 会让 dashboard
            # 容器物理尺寸缩到 N 倍，CSS Grid auto-fit 检测到容器宽度变小 → 自动回流到少一列
            # （3 列变 2 列），用户感觉「整体 URL 大小跟着缩放 slider 在变」。
            # 现在只走 transform: scale + transformBox: fill-box —— paint-scale，不 layout-reflow。
            # 同时把 transform 应用到所有 body 直接子元素（不只是 firstElementChild），
            # dashboard 多根节点（如 header+main+footer 三段式）也能均匀缩放。
            "(function(){"
            "  function __kioskApplyZoom(){"
            "    try{"
            "      var body=document.body;"
            "      if(!body)return false;"
            # 读取用户 zoom（默认值 1.0）
            "      var userZoom=parseFloat(window.__kioskUserZoom||'1.0')||1.0;"
            "      if(userZoom<0.3)userZoom=0.3;"
            "      if(userZoom>3.0)userZoom=3.0;"
            # 应用到所有 body 直接子元素（绕开 debug label）
            "      var kids=body.children;"
            "      var i,n;"
            "      for(i=0,n=kids.length;i<n;i++){"
            "        var k=kids[i];"
            "        if(k.id==='__kiosk_fit_dbg')continue;"
            "        k.style.transform='scale('+userZoom+')';"
            "        k.style.transformOrigin='center center';"
            "        k.style.transformBox='fill-box';"
            "      }"
            "      var dbg=document.getElementById('__kiosk_fit_dbg');"
            "      if(!dbg){"
            "        dbg=document.createElement('div');"
            "        dbg.id='__kiosk_fit_dbg';"
            "        dbg.style.cssText='position:fixed;top:2px;left:2px;background:#0f0;color:#000;padding:2px 6px;font:11px monospace;z-index:2147483647;line-height:1.2';"
            "        body.appendChild(dbg);"
            "      }"
            "      dbg.textContent='kiosk zoom '+userZoom.toFixed(2);"
            "      return true;"
            "    }catch(e){return false;}"
            "  }"
            "  function __kioskApplyZoomStart(){"
            "    __kioskApplyZoom();"
            "    [200,800,2000,5000,10000].forEach(function(d){setTimeout(__kioskApplyZoom,d);});"
            "  }"
            "  if(document.readyState==='loading'){"
            "    document.addEventListener('DOMContentLoaded',__kioskApplyZoomStart);"
            "  }else{"
            "    __kioskApplyZoomStart();"
            "  }"
            "  window.addEventListener('load',function(){"
            "    [100,500,2000,5000].forEach(function(d){setTimeout(__kioskApplyZoom,d);});"
            "  });"
            "  window.addEventListener('resize',function(){setTimeout(__kioskApplyZoom,200);});"
            "  try{"
            "    var mo=new MutationObserver(function(){"
            "      clearTimeout(window.__kioskMoT);"
            "      window.__kioskMoT=setTimeout(__kioskApplyZoom,500);"
            "    });"
            "    mo.observe(document.documentElement,{childList:true,subtree:true,attributes:true});"
            "  }catch(e){}"
            "})();"
        )
        try:
            r = self.call("Page.addScriptToEvaluateOnNewDocument",
                          {"source": js_src}, timeout=5)
            self._kiosk_css_id = r.get("identifier") if isinstance(r, dict) else None
        except Exception:
            # 注册失败不影响后续导航，只是不注入 CSS
            self._kiosk_css_id = None

    def alive(self):
        if self._dead:
            # v0.1.62：发送超时判死。进程可能还活着，但已经不能用了。
            return False
        if self.proc is None or self.proc.poll() is not None:
            return False
        return self.ws is not None

    def status(self):
        """给设置页看的实时状态。"""
        if self.proc is None:
            return {"running": False, "exit_code": None, "ws_url": self._ws_url}
        rc = self.proc.poll()
        return {
            "running": rc is None and not self._dead,
            "exit_code": rc,
            "pid": self.proc.pid,
            "ws_url": self._ws_url,
            "window": list(self.window),
        }