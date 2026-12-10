"""产品总览页截图：主表 + 展开行（该父体的广告活动子表）。

用法：
    venv/Scripts/python.exe tools/shot_board.py <tag> [light|dark] [父SKU] [cov]

不传父SKU 时展开第一行；传了就先用搜索框筛到该父体再展开（挑有广告的看子表更直观）。
第 4 个参数写 cov 会先点一次「读取广告状态」，把广告条数列填满再截图。
环境变量 BOARD_SHOP_ID 指定店铺，BOARD_PERIOD 指定区间（如「本年」「近 30 天」）。

图片落在 tools/ui_shots/<tag>/board-main.png、board-expand.png。
只读页面：不点暂停 / 复制 / 关闭广告，不会改任何线上数据。
"""
import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8000"
OUT_ROOT = Path(__file__).resolve().parent / "ui_shots"


def main() -> int:
    tag = sys.argv[1] if len(sys.argv) > 1 else "board"
    scheme = sys.argv[2] if len(sys.argv) > 2 else "light"
    sku = sys.argv[3] if len(sys.argv) > 3 else ""
    with_cov = len(sys.argv) > 4 and sys.argv[4] == "cov"
    out_dir = OUT_ROOT / tag
    out_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", args=["--no-proxy-server"])
        page = browser.new_page(viewport={"width": 1600, "height": 1100},
                                device_scale_factor=1,
                                color_scheme=scheme)
        page.goto(BASE, wait_until="networkidle")
        page.wait_for_timeout(1200)

        btn = page.locator("nav button:visible", has_text="产品总览").first
        if btn.count() == 0:
            print("找不到「产品总览」Tab")
            return 1
        btn.click()

        # BOARD_SHOP_ID 可指定店铺；不传就沿用页面默认的第一家店。
        shop_id = os.environ.get("BOARD_SHOP_ID", "").strip()
        if shop_id:
            try:
                # 等店铺列表真的加载出来再选，否则会被 tab 的默认店铺覆盖
                page.wait_for_selector(f"select option[value='{shop_id}']",
                                       state="attached", timeout=60000)
                page.wait_for_timeout(600)
                page.locator("select").first.select_option(shop_id)
                page.wait_for_timeout(3500)
            except Exception as exc:
                print(f"未能切到店铺 {shop_id}，继续使用默认店铺：{exc}")

        # 区间：BOARD_PERIOD=本年 / 近 30 天 / 本月 …（按按钮文字点）
        period = os.environ.get("BOARD_PERIOD", "").strip()
        if period:
            for _ in range(3):
                try:
                    page.locator("button.seg-item:visible", has_text=period).first.click()
                    page.wait_for_timeout(900)
                    active = page.locator("button.seg-item.is-active").all_inner_texts()
                    if any(period in t for t in active):
                        break
                except Exception as exc:
                    print(f"切换区间 {period} 失败：{exc}")
            else:
                print(f"未能切到区间 {period}，继续使用默认区间")
            page.wait_for_timeout(2500)

        # 等主表出数：表格里出现数据行（不是空态文案）
        try:
            page.wait_for_selector("table tbody tr", timeout=90000)
        except Exception:
            print("主表加载超时，仍尝试截图")
        page.wait_for_timeout(2500)

        if sku:
            box = page.locator("input[placeholder*='搜索父']").first
            if box.count() > 0:
                box.fill(sku)
                page.wait_for_timeout(900)

        # 商品图都走 /api/image-proxy，1300 多张图会把后端线程池占满，
        # 紧接着的展开请求会排队；先等图片这一波静下来再点。
        try:
            page.wait_for_load_state("networkidle", timeout=90000)
        except Exception:
            print("图片未完全加载，继续（不影响表格截图）")

        if with_cov:
            cov = page.locator("button:visible", has_text="读取广告状态").first
            if cov.count() > 0:
                cov.click()
                try:
                    page.wait_for_function(
                        """() => {
                            const btn = [...document.querySelectorAll('button')]
                                .find(b => b.textContent.includes('广告状态'));
                            return !!btn && !btn.disabled && !btn.textContent.includes('…');
                        }""",
                        timeout=240000,
                    )
                except Exception:
                    print("读取广告状态超时，仍尝试截图")
                page.wait_for_timeout(1500)

        # 广告状态和活动明细是进店铺自动同步的：等「开启花费」列真的出数再截图，
        # 否则截到的是清一色「—」。
        try:
            page.wait_for_function(
                """() => {
                    const t = document.body.innerText;
                    return t.includes('已全关') || t.includes('开启中') || t.includes('未花钱');
                }""",
                timeout=240000,
            )
        except Exception:
            print("广告状态未在 4 分钟内同步完，仍尝试截图")
        page.wait_for_timeout(800)

        page.screenshot(path=str(out_dir / "board-main.png"))
        print(f"已保存 {out_dir / 'board-main.png'}")

        # 展开第一行：点行首的展开箭头（title 里写了用途）
        arrows = page.locator("table tbody tr button[title*='展开']")
        if arrows.count() == 0:
            print("没有可展开的行（当前筛选下无数据）")
            browser.close()
            return 0
        arrows.first.click()
        # 展开要翻全店活动，第一次十几秒；等展开区里「正在读取」消失再截图
        try:
            page.wait_for_function(
                """() => {
                    const cells = [...document.querySelectorAll('table tbody tr td[colspan]')];
                    return cells.length > 0 && !cells.some(c => c.innerText.includes('正在读取'));
                }""",
                timeout=240000,
            )
        except Exception:
            print("展开行加载超时，仍尝试截图")
        page.wait_for_timeout(1200)
        page.screenshot(path=str(out_dir / "board-expand.png"))
        print(f"已保存 {out_dir / 'board-expand.png'}")

        # 顺手报告一下表里到底有多少行、展开行里有几条活动
        rows = page.locator("table tbody tr").count()
        sub = page.locator("table tbody tr table tbody tr").count()
        print(f"主表行数={rows}  展开行内活动数={sub}")

        browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
