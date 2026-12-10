"""给每个 Tab 截一张图，用来对照改造前后的视觉差异。

用法：
    venv/Scripts/python.exe tools/shot_ui.py before
    venv/Scripts/python.exe tools/shot_ui.py after

图片落在 tools/ui_shots/<tag>/<tab>.png。
只读页面、不点任何会改数据的按钮。
"""
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8000"
OUT_ROOT = Path(__file__).resolve().parent / "ui_shots"

TABS = [
    ("board", "产品总览"),
    ("rename", "组合改名"),
    ("auto", "自动广告"),
    ("adCopy", "出单复制广告"),
    ("manual", "手动广告"),
    ("daily", "店铺日报"),
    ("finance", "财务核算"),
    ("sync", "同步与设置"),
]

# 「组合改名」要先点「生成预览」才有表格，这里不点（一个组合 4~10 秒，且要真连赛狐）。
# 需要带数据的截图用 tools/shot_rename.py。


def main() -> int:
    tag = sys.argv[1] if len(sys.argv) > 1 else "shot"
    scheme = sys.argv[2] if len(sys.argv) > 2 else "light"
    out_dir = OUT_ROOT / tag
    out_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", args=["--no-proxy-server"])
        page = browser.new_page(viewport={"width": 1600, "height": 1100},
                                device_scale_factor=1,
                                color_scheme=scheme)
        page.goto(BASE, wait_until="networkidle")
        page.wait_for_timeout(1200)

        # 先载入本地商品库，否则各页面都是空态，看不出真实排版
        load_btn = page.locator("button:visible", has_text="载入本地商品库").first
        if load_btn.count() > 0:
            load_btn.click()
            try:
                page.wait_for_selector("text=投放与预算策略", timeout=45000)
            except Exception:
                print("载入本地商品库超时，继续截图")
            page.wait_for_timeout(1500)

        for tab, label in TABS:
            # 顶部 Tab 按钮按文案点，避免依赖内部结构
            btn = page.locator(f"nav button:visible", has_text=label).first
            if btn.count() == 0:
                print(f"跳过 {tab}：找不到「{label}」")
                continue
            btn.click()
            page.wait_for_timeout(900)
            path = out_dir / f"{tab}.png"
            page.screenshot(path=str(path), full_page=False)
            print(f"已保存 {path}")

        browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
