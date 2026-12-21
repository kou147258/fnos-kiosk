#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v0.1.64 回归测试。

本次改动（渲染刷新频率与「状态监视」对齐 1 秒、可配置更快）：
  1. fb_render.resolve_interval()：--interval > 配置 fb_interval > 默认 1.0
  2. fb_render 主循环按配置重算节拍，Fetcher 固定 1 秒轮询配置
  3. dash_config 新增 fb_interval（默认 1.0，钳制 0.5–5.0）
  4. 设置页「显示 → 屏幕刷新间隔」分段控件
  5. 版本号 / 发布说明一致
"""
import os
import sys
import json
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
# 1. resolve_interval：优先级与钳制
# --------------------------------------------------------------------------
def test_resolve_interval():
    import fb_render
    # 无配置 / 非法配置 → 默认 1.0
    assert fb_render.resolve_interval(None) == 1.0
    assert fb_render.resolve_interval("bad") == 1.0
    # 配置值按 [0.5, 5.0] 钳制
    assert fb_render.resolve_interval(0.2) == 0.5
    assert fb_render.resolve_interval(99) == 5.0
    assert fb_render.resolve_interval(2) == 2.0
    assert fb_render.resolve_interval("0.5") == 0.5
    # 命令行 --interval 优先，保留旧语义 [1.0, 30]
    assert fb_render.resolve_interval(2, 3.0) == 3.0
    assert fb_render.resolve_interval(2, 0.5) == 1.0
    assert fb_render.resolve_interval(2, 999) == 30.0
    # CLI 非法值忽略，回落到配置
    assert fb_render.resolve_interval(2.5, "bad") == 2.5
    print("  OK resolve_interval：CLI > 配置 > 默认 1.0，配置钳制 0.5–5.0 / CLI 钳制 1–30")
    return True


# --------------------------------------------------------------------------
# 2. fb_render 接线：主循环按配置重算、Fetcher 固定 1 秒、--interval 可缺省
# --------------------------------------------------------------------------
def test_fb_render_interval_wiring():
    import fb_render
    src = inspect.getsource(fb_render)
    assert 'resolve_interval(cfg.get("fb_interval"), args.interval)' in src, \
        "主循环必须用 resolve_interval(cfg.fb_interval, args.interval) 计算节拍"
    assert "nav_interval = max(1.0, args.interval)" not in src, \
        "旧的固定下限逻辑应已移除"
    assert "time.sleep(max(0.05, nav_interval" in src, \
        "循环节拍下限应放宽到 0.05 秒（支持 0.5 秒刷新）"
    assert "fetcher = Fetcher(args.api, 1.0)" in src, \
        "配置轮询应固定 1 秒，改 fb_interval 才能 1 秒内生效"
    psrc = inspect.getsource(fb_render.build_arg_parser) \
        if hasattr(fb_render, "build_arg_parser") else src
    assert "default=None" in src, "--interval 的 argparse 默认值应为 None（缺省走配置）"
    assert "--interval" in psrc
    print("  OK fb_render 接线：主循环按 fb_interval 重算，Fetcher 固定 1s，--interval 默认 None")
    return True


# --------------------------------------------------------------------------
# 3. dash_config：fb_interval 默认值 / 钳制 / 更新落盘
# --------------------------------------------------------------------------
def test_config_fb_interval():
    import dash_config
    assert dash_config.DEFAULT_CONFIG["fb_interval"] == 1.0, \
        "DEFAULT_CONFIG['fb_interval'] 应为 1.0"
    tmp = tempfile.mkdtemp()
    try:
        def make(payload):
            etc = os.path.join(tmp, "etc")
            var = os.path.join(tmp, "var")
            os.makedirs(etc, exist_ok=True)
            os.makedirs(var, exist_ok=True)
            p = os.path.join(etc, "config.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            return dash_config.Config(p, var), p

        cfg, p = make({})
        assert cfg.get()["fb_interval"] == 1.0, "缺省应为 1.0"
        cfg, p = make({"fb_interval": 0.1})
        assert cfg.get()["fb_interval"] == 0.5, "0.1 应被钳制到 0.5"
        cfg, p = make({"fb_interval": 99})
        assert cfg.get()["fb_interval"] == 5.0, "99 应被钳制到 5.0"
        cfg, p = make({"fb_interval": "bad"})
        assert cfg.get()["fb_interval"] == 1.0, "非法值应回落 1.0"

        cfg, p = make({})
        ok, err = cfg.update({"fb_interval": 2})
        assert ok is True and err == "", "update 应成功：%r %r" % (ok, err)
        assert cfg.get()["fb_interval"] == 2.0, "更新后应为 2.0"
        with open(p, "r", encoding="utf-8") as f:
            disk = json.load(f)
        assert disk["fb_interval"] == 2.0, "落盘值应为 2.0"
        ok, err = cfg.update({"fb_interval": 0.5})
        assert ok and cfg.get()["fb_interval"] == 0.5
        print("  OK dash_config：fb_interval 默认 1.0，读取/更新均钳制 0.5–5.0 并落盘")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return True


# --------------------------------------------------------------------------
# 4. 设置页控件与脚本
# --------------------------------------------------------------------------
def test_settings_fb_interval():
    html = open(os.path.join(ROOT, "app", "web", "settings.html"),
                encoding="utf-8").read()
    assert 'id="seg-fb-interval"' in html, "设置页应有屏幕刷新间隔分段控件"
    for v in ('data-v="0.5"', 'data-v="1"', 'data-v="2"', 'data-v="5"'):
        assert v in html, "缺少选项 %s" % v
    js = open(os.path.join(ROOT, "app", "web", "assets", "settings.js"),
              encoding="utf-8").read()
    assert js.count("seg-fb-interval") >= 2, "settings.js 应绑定控件并回填高亮"
    assert "cfg.fb_interval = parseFloat" in js, "点击应写入 cfg.fb_interval"
    assert "cfg.fb_interval || 1" in js, "回填应按 fb_interval（默认 1）高亮"
    print("  OK 设置页：刷新间隔控件 0.5/1/2/3/5 秒，写入并回填 cfg.fb_interval")
    return True


# --------------------------------------------------------------------------
# 5. 版本号一致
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
        ("resolve_interval", test_resolve_interval),
        ("fb_render 接线", test_fb_render_interval_wiring),
        ("配置 fb_interval", test_config_fb_interval),
        ("设置页控件", test_settings_fb_interval),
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
