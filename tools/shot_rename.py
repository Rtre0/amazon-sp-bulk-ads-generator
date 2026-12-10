"""给「广告组合客单价排名 · 批量改名」页截图（v2.26）。

用法：
    venv/Scripts/python.exe tools/shot_rename.py rn [light|dark]

店铺默认用占位编号，截真实店铺时传环境变量：
    RN_SHOP_ID=你的店铺ID venv/Scripts/python.exe tools/shot_rename.py rn dark

图片落在 tools/ui_shots/<tag>/rename-<scheme>.png。
只读页面 + 只调预览接口，不会点「一键修改」，所以不会改任何线上数据。
"""
import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8000"
OUT_ROOT = Path(__file__).resolve().parent / "ui_shots"
# 店铺编号从环境变量取，避免把真实店铺写进仓库；不传则用占位值。
SHOP_ID = os.environ.get("RN_SHOP_ID", "100001")


def main() -> int:
    tag = sys.argv[1] if len(sys.argv) > 1 else "rn"
    scheme = sys.argv[2] if len(sys.argv) > 2 else "light"
    out_dir = OUT_ROOT / tag
    out_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", args=["--no-proxy-server"])
        page = browser.new_page(viewport={"width": 1600, "height": 1100},
                                device_scale_factor=1,
                                color_scheme=scheme)
        page.goto(BASE, wait_until="networkidle")
        page.wait_for_timeout(1000)

        btn = page.locator("nav button:visible", has_text="组合改名").first
        if btn.count() == 0:
            print("找不到「组合改名」按钮")
            return 1
        btn.click()
        page.wait_for_timeout(1200)

        sel = page.locator("select:visible").first
        if sel.count() == 0:
            print("找不到店铺下拉")
            return 1
        sel.select_option(value=SHOP_ID)
        page.wait_for_timeout(1500)

        chips = page.locator("label:visible", has_text="广告组合")
        page.wait_for_timeout(300)
        print("组合勾选项数量：", page.locator("input[type=checkbox]:visible").count())

        shot_empty = out_dir / f"rename-{scheme}-empty.png"
        page.screenshot(path=str(shot_empty), full_page=False)
        print("已保存", shot_empty)

        gen = page.locator("button:visible", has_text="生成预览").first
        if gen.count() == 0:
            print("找不到「生成预览」按钮")
            return 1
        gen.click()
        try:
            page.wait_for_selector("table thead th:has-text('新排名')", timeout=90000)
            page.wait_for_timeout(1200)
        except Exception:
            print("等预览表格超时，截当前状态")

        shot = out_dir / f"rename-{scheme}.png"
        page.screenshot(path=str(shot), full_page=False)
        print("已保存", shot)

        # 表格在 max-height 的滚动容器里，整表截图会失败，单独截当前可视区
        try:
            shot2 = out_dir / f"rename-{scheme}-table.png"
            page.screenshot(path=str(shot2), clip={"x": 0, "y": 250, "width": 1600, "height": 700})
            print("已保存", shot2)
        except Exception as exc:  # noqa: BLE001 - 截图失败不影响主流程
            print("表格截图跳过：", exc)

        browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
