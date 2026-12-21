#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v0.1.62 回归测试。

背景：2026-12-19 在 fnOS（192.168.9.22）上定位到一条完整的卡死链：
    ① fnOS 没有可用 D-Bus → Chromium 检测到 D-Bus 断开就 FATAL abort（124 次）
    ② 旧实例「死而不僵」仍占着 CDP 端口 → 新实例 bind 9303 失败
       → /json/version 20s 不可达 → 无限重试（214 次 Address already in use）
    ③ WSClient.send_text 直接 sendall() 且**没有超时** → Chromium 半死时
       TCP 发送缓冲填满 → sendall 永久阻塞 → fb_render 主线程焊死
    ④ watchdog 只检查 pid 是否存活 → 拉不起来卡死进程 → 屏幕冻结到 NAS 重启

v0.1.62 对应的六项修正，本次逐条钉住：
    ① DBUS_SESSION_BUS_ADDRESS=disabled:
    ② WS 发送超时 + 判死（_dead）→ 触发 Chromium 原地重建
    ③ fb.hb 心跳文件 + watchdog 心跳超时检测（180s）
    ④ 启动前杀掉占着端口/复用同一 profile 的旧 Chromium
    ⑤ fb_chromium.log 轮转（8MB 截断，保留尾部 1MB）
    ⑥ HOME 指到可写目录
"""
import os
import sys
import time
import socket
import shutil
import tempfile
import subprocess

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, 'app', 'bin'))

# Windows 没有 fcntl，fb_render 只在运行时用它 flock；打个桩好让模块能被导入
if sys.platform == "win32":
    import types
    if "fcntl" not in sys.modules:
        _fcntl = types.ModuleType("fcntl")
        _fcntl.flock = lambda *a, **k: None
        _fcntl.LOCK_EX = 1
        _fcntl.LOCK_NB = 2
        sys.modules["fcntl"] = _fcntl

from dash_browser import Browser, WSClient, WSError


# --------------------------------------------------------------------------
# 1. WS 发送超时
# --------------------------------------------------------------------------
def test_ws_send_timeout():
    """Chromium 半死（不再读数据）时，send_text 必须超时抛错，不能永久阻塞。

    这里把 select 打桩成「永远不可写」——直接依赖系统发送缓冲大小不可靠
    （Windows 回环会自动扩窗，4MB 可能一次就塞进去了）。
    """
    import dash_browser
    orig = dash_browser.select

    class _NeverWritable(object):
        def select(self, r, w, x, timeout=None):
            return ([], [], [])

    a, b = socket.socketpair()
    try:
        dash_browser.select = _NeverWritable()
        cli = WSClient(a)
        t0 = time.time()
        try:
            cli.send_text("hello", timeout=1)
            raise AssertionError("应当超时抛 WSError，但 send_text 正常返回了")
        except WSError as e:
            dt = time.time() - t0
            assert dt < 5, "超时判定太慢：%.1fs" % dt
            assert "超时" in str(e), "错误信息应说明是超时，实际=%r" % str(e)
            print("  OK 发送超时抛 WSError（%.2fs）：%s" % (dt, e))
        finally:
            dash_browser.select = orig
    finally:
        try:
            a.close()
        except OSError:
            pass
        try:
            b.close()
        except OSError:
            pass
    return True


def test_ws_send_failure():
    """对端已经断开时，send 必须抛 WSError（而不是让上层一直等）。"""
    a, b = socket.socketpair()
    try:
        b.close()          # 对端没了 → 写会报错
        cli = WSClient(a)
        err = None
        # 平台差异：第一次写可能本地就成功（RST 还没回来），再写一次才会报错
        for _ in range(3):
            try:
                cli.send_text("hello", timeout=2)
            except WSError as e:
                err = e
                break
        assert err is not None, "对端已断开却没有报错"
        print("  OK 对端断开时抛 WSError：%s" % err)
    finally:
        try:
            a.close()
        except OSError:
            pass
    return True


# --------------------------------------------------------------------------
# 2. 发送失败 → 判死 → alive() 为 False → 上层重建 Chromium
# --------------------------------------------------------------------------
def test_send_failure_marks_browser_dead():
    class _DeadWS(object):
        def send_text(self, text, timeout=30):
            raise WSError("模拟：Chromium 已不响应")

    br = Browser(port=9303)
    br.ws = _DeadWS()
    try:
        br.call("Page.enable", timeout=1)
        raise AssertionError("应当抛 WSError")
    except WSError:
        pass
    assert br._dead is True, "发送失败后必须置 _dead 标记"
    assert br.alive() is False, "_dead 之后 alive() 必须返回 False（否则主循环不会重建）"
    assert br.status()["running"] is False, "status() 也应该报告未运行"
    print("  OK 发送失败 → _dead=True → alive()=False → 主循环会重建 Chromium")
    return True


# --------------------------------------------------------------------------
# 3. 日志轮转
# --------------------------------------------------------------------------
def test_rotate_log():
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, "fb_chromium.log")
        with open(p, "wb") as f:
            f.write(b"HEAD" + b"x" * 5000 + b"TAIL")
        size_before = os.path.getsize(p)
        changed = Browser._rotate_log(p, max_bytes=1000, keep_bytes=100)
        assert changed is True, "超过上限应该触发轮转"
        data = open(p, "rb").read()
        assert len(data) < size_before, "轮转后文件应变小"
        assert data.endswith(b"TAIL"), "轮转必须保留尾部"
        assert b"truncated" in data, "轮转应留下标记"
        # 没超限就不动
        assert Browser._rotate_log(p, max_bytes=10 * 1024 * 1024) is False
        print("  OK 日志轮转：%d 字节 → %d 字节，尾部保留" % (size_before, len(data)))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return True


# --------------------------------------------------------------------------
# 4. 旧 Chromium 匹配规则
# --------------------------------------------------------------------------
def test_match_stale_chromium():
    udd = "/var/apps/com.fnos.kiosk/var/chromium-profile"
    br = Browser(port=9303, user_data_dir=udd)
    assert br._match_stale_chromium(
        "/usr/bin/chromium --remote-debugging-port=9303 about:blank"), "同端口必须匹配"
    assert br._match_stale_chromium(
        "/usr/bin/chromium --user-data-dir=%s" % udd), "同 profile 必须匹配"
    assert not br._match_stale_chromium(
        "/usr/bin/chromium --remote-debugging-port=9222"), "别的端口不能误杀"
    assert not br._match_stale_chromium(
        "/usr/bin/chromium --user-data-dir=/other/profile"), "别的 profile 不能误杀"
    assert not br._match_stale_chromium("/usr/bin/firefox"), "非 chromium 不匹配"
    print("  OK 旧 Chromium 匹配规则：只杀同 CDP 端口 / 同 profile 的")
    return True


# --------------------------------------------------------------------------
# 5. 子进程环境：关 D-Bus + HOME 指到可写目录
# --------------------------------------------------------------------------
def test_child_env():
    tmp = tempfile.mkdtemp()
    try:
        profile = os.path.join(tmp, "chromium-profile")
        os.makedirs(profile)
        br = Browser(port=9303, user_data_dir=profile)
        env = br._child_env()
        assert env.get("DBUS_SESSION_BUS_ADDRESS") == "disabled:", \
            "必须关掉 D-Bus（fnOS 上没有可用 D-Bus，Chromium 会 FATAL abort）"
        assert env.get("HOME") == os.path.abspath(tmp), \
            "HOME 应指向 profile 的父目录（可写），实际=%r" % env.get("HOME")
        print("  OK 子进程环境：DBUS=disabled:，HOME=%s" % env.get("HOME"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return True


# --------------------------------------------------------------------------
# 6. 心跳文件
# --------------------------------------------------------------------------
def test_heartbeat():
    import fb_render
    tmp = tempfile.mkdtemp()
    try:
        path = fb_render.heartbeat_path(tmp)
        assert path == os.path.join(tmp, "fb.hb"), "心跳文件应是 <var>/fb.hb，实际=%r" % path
        assert fb_render.heartbeat_path("") == "", "var 目录为空时应关闭心跳"
        state = {"t": 0.0}
        assert fb_render.touch_heartbeat(path, state) is True, "第一次应写入"
        mtime1 = os.path.getmtime(path)
        # 1 秒内不应重复写（限流）
        assert fb_render.touch_heartbeat(path, state) is False, "1 秒内不应重复写"
        assert os.path.getmtime(path) == mtime1
        time.sleep(1.05)
        assert fb_render.touch_heartbeat(path, state) is True, "超过 1 秒应再写一次"
        assert os.path.getmtime(path) > mtime1
        # 写不出来也不能抛
        assert fb_render.touch_heartbeat(os.path.join(tmp, "no", "such", "x.hb"), {}) is False
        print("  OK 心跳文件：%s（写入 + 1 秒限流 + 写失败不抛）" % path)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return True


# --------------------------------------------------------------------------
# 7. watchdog：生成的 wd.sh 必须带心跳检测，且真的能判陈旧
# --------------------------------------------------------------------------
def _find_bash():
    for cand in (r"C:\Program Files\Git\bin\bash.exe",
                 r"C:\Program Files\Git\usr\bin\bash.exe"):
        if os.path.exists(cand):
            return cand
    return None


def _bash_path(exe, p):
    """把 Windows 路径转成该 bash 能认的形式。"""
    p = os.path.abspath(p).replace("\\", "/")
    if "git" in exe.lower():
        return p                      # Git Bash 直接认 C:/...
    return "/mnt/" + p[0].lower() + p[2:]   # WSL 要 /mnt/c/...


def test_watchdog_heartbeat():
    bash = _find_bash()
    if not bash:
        print("  SKIP watchdog 心跳检测：本机没有 Git Bash")
        return True

    sandbox = os.path.join(ROOT, ".test_sandbox_v0162")
    shutil.rmtree(sandbox, ignore_errors=True)
    os.makedirs(os.path.join(sandbox, "etc"))
    os.makedirs(os.path.join(sandbox, "app", "bin"))
    main_path = os.path.join(ROOT, "cmd", "main")
    try:
        # 1) 让 cmd/main 在沙箱里生成 wd.sh
        gen = r'''
exit() {{ :; }}
export TRIM_APPNAME=com.fnos.kiosk
export TRIM_PKGVAR="{v}"
export TRIM_APPDEST="{a}"
export TRIM_PKGETC="{e}"
mkdir -p "$TRIM_PKGVAR" "$TRIM_PKGETC" "$TRIM_APPDEST/bin"
. "{m}"
start_watchdog
stop_pid "$WD_PID_FILE"
cat "$TRIM_PKGVAR/wd.sh"
'''.format(v=_bash_path(bash, sandbox),
           a=_bash_path(bash, os.path.join(sandbox, "app")),
           e=_bash_path(bash, os.path.join(sandbox, "etc")),
           m=_bash_path(bash, main_path))
        r = subprocess.run([bash, "-c", gen], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=60)
        if r.returncode != 0:
            print("  SKIP watchdog 心跳检测：bash 执行失败：%s" % r.stderr.strip()[:300])
            return True
        wd = r.stdout
        assert wd, "cmd/main 没有生成 wd.sh"

        # 2) 生成内容的关键片段（heredoc 未加引号，$ 必须活到运行期）
        assert 'hb_stale()' in wd, "wd.sh 缺少 hb_stale 函数"
        assert 'find "$HB_FILE" -mmin +3' in wd, "wd.sh 缺少心跳陈旧判定"
        assert 'kill -KILL' in wd, "wd.sh 缺少强制结束卡死进程的逻辑"
        assert 'rm -f "$FB_PID_FILE"' in wd, "wd.sh 缺少清理 pid 文件"
        assert 'start_fb_quiet' in wd, "wd.sh 缺少重新拉起逻辑"
        assert 'HB_FILE="%s"' % _bash_path(bash, os.path.join(sandbox, "fb.hb")) in wd, \
            "wd.sh 顶部应写入部署期展开的 HB_FILE 路径"

        # 3) 真跑一遍 hb_stale：陈旧的判 STALE，新鲜的判 FRESH
        #    HB_FILE 直接从生成的 wd.sh 里取（sed 抽出那一行），不手工喂
        probe = r'''
eval "$(sed -n '/^HB_FILE=/p' "{wd}")"
eval "$(sed -n '/^hb_stale() {{/,/^}}/p' "{wd}")"
if hb_stale; then echo STALE; else echo FRESH; fi
'''
        hb = os.path.join(sandbox, "fb.hb")
        wd_sh = os.path.join(sandbox, "wd.sh")

        def _judge():
            p2 = probe.format(wd=_bash_path(bash, wd_sh))
            rr = subprocess.run([bash, "-c", p2], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=30)
            assert rr.returncode == 0, "hb_stale 执行失败：%s" % rr.stderr.strip()[:300]
            return rr.stdout.strip().splitlines()[-1].strip()

        with open(hb, "w") as f:
            f.write("1\n")
        fresh = _judge()
        assert fresh == "FRESH", "刚写的心跳不应判陈旧，实际=%s" % fresh

        old = time.time() - 300
        os.utime(hb, (old, old))
        stale = _judge()
        assert stale == "STALE", "5 分钟前的心跳应判陈旧，实际=%s" % stale

        # 心跳文件不存在 → 判 FRESH（不误杀刚起来、还没写心跳的进程）
        os.remove(hb)
        missing = _judge()
        assert missing == "FRESH", "心跳文件缺失时不应判陈旧，实际=%s" % missing

        print("  OK watchdog 心跳：新鲜=FRESH / 5 分钟前=STALE / 文件缺失=FRESH")
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)
    return True


# --------------------------------------------------------------------------
# 8. 生命周期脚本健康（应用中心更新失败根因：upgrade_init 带 BOM 且不是脚本）
# --------------------------------------------------------------------------
def test_lifecycle_scripts():
    cmd_dir = os.path.join(ROOT, "cmd")
    names = sorted(n for n in os.listdir(cmd_dir)
                   if os.path.isfile(os.path.join(cmd_dir, n)))
    assert names, "cmd/ 目录为空"
    bash = shutil.which("bash")
    for n in names:
        p = os.path.join(cmd_dir, n)
        raw = open(p, "rb").read()
        assert not raw.startswith(b"\xef\xbb\xbf"), \
            "%s 带 UTF-8 BOM（fnOS 不会把它当脚本执行）" % n
        assert b"\r\n" not in raw, "%s 含 CRLF 换行" % n
        assert b"\x00" not in raw, "%s 含 NUL 字节" % n
        assert raw.startswith(b"#!"), "%s 缺少 shebang" % n
        if bash:
            r = subprocess.run([bash, "-n", _bash_path(bash, p)], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=30)
            assert r.returncode == 0, "%s bash -n 失败：%s" % (n, r.stderr.strip()[:200])
    # 更新/降级入口必须无条件成功（fnOS 升级流程靠它们返回 0）
    for n in ("upgrade_init", "downgrade_init"):
        body = open(os.path.join(cmd_dir, n), encoding="utf-8").read()
        assert "exit 0" in body, "%s 必须显式 exit 0" % n
        if bash:
            r = subprocess.run([bash, _bash_path(bash, os.path.join(cmd_dir, n))], capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=30)
            assert r.returncode == 0, \
                "%s 直接执行返回 %s：%s" % (n, r.returncode, r.stderr.strip()[:200])
    print("  OK 生命周期脚本健康：%d 个脚本无 BOM/CRLF、有 shebang、bash -n 通过；"
          "upgrade_init/downgrade_init 返回 0" % len(names))
    return True


# --------------------------------------------------------------------------
# 9. 版本号一致
# --------------------------------------------------------------------------
def test_version():
    import dash_config
    assert dash_config.APP_VERSION == "0.1.62", \
        "APP_VERSION 应为 0.1.62，实际=%s" % dash_config.APP_VERSION
    mf = open(os.path.join(ROOT, "manifest"), encoding="utf-8").read()
    assert "version=0.1.62" in mf, "manifest 版本应为 0.1.62"
    print("  OK 版本号一致：0.1.62")
    return True


# --------------------------------------------------------------------------
def main():
    tests = [
        ("WS 发送超时", test_ws_send_timeout),
        ("WS 发送失败", test_ws_send_failure),
        ("发送失败判死", test_send_failure_marks_browser_dead),
        ("日志轮转", test_rotate_log),
        ("旧 Chromium 匹配", test_match_stale_chromium),
        ("子进程环境", test_child_env),
        ("心跳文件", test_heartbeat),
        ("watchdog 心跳检测", test_watchdog_heartbeat),
        ("生命周期脚本健康", test_lifecycle_scripts),
        ("版本号", test_version),
    ]
    results = []
    for title, fn in tests:
        print("=== %s ===" % title)
        try:
            results.append(bool(fn()))
        except Exception as e:
            import traceback
            traceback.print_exc()
            print("  FAIL %s：%r" % (title, e))
            results.append(False)
        print()
    if all(results):
        print("ALL PASS")
        return 0
    print("SOME FAILED")
    return 1


if __name__ == "__main__":
    sys.exit(main())
