#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v0.1.63 回归测试。

本次修的三处：
  1. Chromium 重建路径：尺寸变化 / 死亡重建后都要重新钳制视口、更新
     win_w/win_h 并强制刷新首帧；仅改旋转不再重启 Chromium。
  2. Chromium 日志经管道由 ChromiumLogSink 写入：运行期超限即轮转，
     旧代码「先 open 又丢弃」的重复打开与 fd 泄漏清掉。
  3. /api/fb/diag 增加心跳年龄 / 日志体积 / fb0 实际可写检查（fb_runtime_stats）。
"""
import io
import os
import sys
import time
import shutil
import inspect
import tempfile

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


# --------------------------------------------------------------------------
# 1. ChromiumLogSink：运行期超限轮转，尾部保留，不卡住读线程
# --------------------------------------------------------------------------
def test_log_sink_runtime_rotation():
    from dash_browser import ChromiumLogSink
    tmp = tempfile.mkdtemp()
    try:
        p = os.path.join(tmp, "fb_chromium.log")
        # 预先塞一份旧的大日志：确认启动时也会先轮转
        with open(p, "wb") as f:
            f.write(b"OLD" + b"y" * 6000 + b"OLDTAIL")
        lines = b"".join((b"LINE%04d xxxxxxxxxxxxxxxxxxxx\n" % i) for i in range(600))
        sink = ChromiumLogSink(p, max_bytes=4000, keep_bytes=500)
        pipe = io.BytesIO(lines)
        sink.start(pipe)
        # 等后台线程把 BytesIO 读完退出（最多 5 秒）
        deadline = time.time() + 5
        while sink._thread is not None and sink._thread.is_alive() and time.time() < deadline:
            time.sleep(0.02)
        sink.stop()
        data = open(p, "rb").read()
        assert b"truncated" in data, "运行期超过 max_bytes 必须发生轮转（留下 truncated 标记）"
        assert b"LINE0599" in data, "最后一行日志必须保留（轮转只保留尾部并从那里继续）"
        assert len(data) <= 4000 + 200, "轮转后文件不应继续无界增长，实际=%d" % len(data)
        # 目录不可写（父路径不存在）也不能抛，线程照样排空管道
        bad = os.path.join(tmp, "no-such-dir", "fb_chromium.log")
        sink2 = ChromiumLogSink(bad, max_bytes=100, keep_bytes=50)
        pipe2 = io.BytesIO(b"".join(b"x" * 60 + b"\n" for _ in range(100)))
        sink2.start(pipe2)
        deadline = time.time() + 3
        while sink2._thread is not None and sink2._thread.is_alive() and time.time() < deadline:
            time.sleep(0.02)
        sink2.stop()
        assert not sink2._thread, "读线程应已退出"
        print("  OK ChromiumLogSink：6KB→截断尾部 500B，之后继续写到超限再轮转；写盘失败不阻塞")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return True


# --------------------------------------------------------------------------
# 2. dash_browser.start() 不再重复打开日志，统一走 ChromiumLogSink
# --------------------------------------------------------------------------
def test_browser_start_log_wiring():
    import dash_browser
    src = inspect.getsource(dash_browser.Browser.start)
    assert "ChromiumLogSink" in src, "start() 应通过 ChromiumLogSink 接管日志"
    assert "stdout=child_stdout, stderr=child_stderr" in src, \
        "有日志目标时子进程输出必须接入管道"
    assert "log_path_actual" not in src, "旧的重复打开/泄漏 fd 代码应已移除"
    assert "self._log_sink = sink" in src, "sink 应挂到 Browser 上以便 close() 收尾"
    # close() 必须收尾 sink
    csrc = inspect.getsource(dash_browser.Browser.close)
    assert "sink.stop()" in csrc, "close() 必须停止日志线程并关文件"
    print("  OK Browser.start：日志统一由 ChromiumLogSink 管道接管，close() 负责收尾")
    return True


# --------------------------------------------------------------------------
# 3. fb_render 重建路径：更新尺寸 + 钳制视口 + 刷新首帧；旋转不重启
# --------------------------------------------------------------------------
def test_fb_render_rebuild_paths():
    import fb_render
    src = inspect.getsource(fb_render)
    assert "need_restart = True" not in src, \
        "仅改旋转不应再设置 need_restart（旋转只用 PIL 旋转贴图）"
    assert "rotate = new_rotate" in src, "缺失旋转更新"
    assert "win_w, win_h = new_w, new_h" in src, \
        "窗口尺寸变化后必须同步更新 win_w/win_h（否则死亡重建会用旧尺寸）"
    n_clamp = src.count("_clamp_viewport(browser, win_w, win_h)")
    assert n_clamp >= 3, \
        "首次启动 + 尺寸重建 + 死亡重建都要调用 _clamp_viewport，实际=%d" % n_clamp
    n_reset = src.count("last_frame = None")
    assert n_reset >= 3, "两个重建分支都应重置 last_frame 以强制刷新首帧，实际=%d" % n_reset
    assert "def _clamp_viewport(br, w, h):" in src
    print("  OK fb_render：旋转不重启；尺寸变化更新 win_w/win_h；3 处重建都钳制视口并重置首帧")
    return True


# --------------------------------------------------------------------------
# 4. 诊断指标：fb_runtime_stats
# --------------------------------------------------------------------------
def test_diag_runtime_stats():
    import dash_http
    tmp = tempfile.mkdtemp()
    try:
        with open(os.path.join(tmp, "fb.log"), "wb") as f:
            f.write(b"a" * 123)
        with open(os.path.join(tmp, "fb_chromium.log"), "wb") as f:
            f.write(b"b" * 456)
        # 没有心跳文件
        st = dash_http.fb_runtime_stats(tmp, now=1000.0)
        assert st["hb_exists"] is False and st["hb_age_sec"] is None and st["hb_stale"] is False
        assert st["fb_log_bytes"] == 123 and st["fb_chromium_log_bytes"] == 456
        # 心跳 100 秒前 → 新鲜
        hb = os.path.join(tmp, "fb.hb")
        with open(hb, "w") as f:
            f.write("1\n")
        os.utime(hb, (900, 900))
        st = dash_http.fb_runtime_stats(tmp, now=1000.0)
        assert st["hb_exists"] is True and st["hb_age_sec"] == 100.0 and st["hb_stale"] is False
        # 心跳 500 秒前 → 陈旧（watchdog 阈值 180s）
        os.utime(hb, (500, 500))
        st = dash_http.fb_runtime_stats(tmp, now=1000.0)
        assert st["hb_age_sec"] == 500.0 and st["hb_stale"] is True
        print("  OK fb_runtime_stats：心跳年龄/陈旧判断/两个日志体积 全部正确")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return True


# --------------------------------------------------------------------------
# 5. 设置页诊断显示新字段
# --------------------------------------------------------------------------
def test_settings_diag_fields():
    js = open(os.path.join(ROOT, "app", "web", "assets", "settings.js"),
              encoding="utf-8").read()
    assert "hb_age_sec" in js and "hb_stale" in js, "设置页应显示心跳年龄/陈旧"
    assert "fb_chromium_log_bytes" in js and "fb_log_bytes" in js, "设置页应显示日志体积"
    assert "fb0_effective_writable" in js, "设置页应显示 fb0 实际可写性"
    print("  OK 设置页一键诊断包含心跳 / 日志体积 / fb0 实际可写")
    return True


# --------------------------------------------------------------------------
# 6. 版本号一致
# --------------------------------------------------------------------------
def test_version():
    import dash_config
    assert dash_config.APP_VERSION == "0.1.64", \
        "APP_VERSION 应为 0.1.64，实际=%s" % dash_config.APP_VERSION
    mf = open(os.path.join(ROOT, "manifest"), encoding="utf-8").read()
    assert "version=0.1.64" in mf, "manifest 版本应为 0.1.64"
    rn = os.path.join(ROOT, "RELEASE_NOTES_v0.1.64.txt")
    assert os.path.isfile(rn), "应存在 RELEASE_NOTES_v0.1.64.txt"
    print("  OK 版本号一致：0.1.64")
    return True


# --------------------------------------------------------------------------
def main():
    tests = [
        ("日志管道运行期轮转", test_log_sink_runtime_rotation),
        ("start() 日志接线", test_browser_start_log_wiring),
        ("fb_render 重建路径", test_fb_render_rebuild_paths),
        ("诊断指标", test_diag_runtime_stats),
        ("设置页诊断字段", test_settings_diag_fields),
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
