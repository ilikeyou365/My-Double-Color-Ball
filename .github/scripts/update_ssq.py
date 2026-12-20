#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
双色球开奖数据自动更新脚本（供 GitHub Actions 定时调用）

做什么：
  1. 读取仓库里的 index.html，解析页面内置的 window.__SSQ_DATA 数据块；
  2. 请求福彩官网开奖接口，找出比当前最新期号更新的期次（通常是最新一期）；
  3. 只把新期次插到 draws 数组最前面，并更新 at / count / latest 元信息；
     旧记录原样保留，不改写；
  4. 数据没有新增时不改动 index.html，直接退出。

数据格式（与页面一致）：
  期号|红1,红2,红3,红4,红5,红6|蓝球|开奖日期|一等奖,二等奖,三等奖,四等奖,五等奖,六等奖,福运奖
"""

import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

INDEX_FILE = os.environ.get("SSQ_INDEX_FILE", "index.html")

OFFICIAL_API = (
    "https://www.cwl.gov.cn/cwl_admin/front/cwlkj/search/kjxx/findDrawNotice"
    "?name=ssq&pageNo={page}&pageSize=30&systemType=PC"
)
# 官网直连失败时的公共代理兜底
PROXY_TEMPLATES = [
    "https://api.allorigins.win/raw?url={q}",
    "https://api.codetabs.com/v1/proxy?quest={q}",
]
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.cwl.gov.cn/ygkj/wqkjgg/ssq/",
    "Accept": "application/json, text/plain, */*",
}
CST = timezone(timedelta(hours=8))


def fetch_json(url, timeout=20, retries=3):
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            return json.loads(raw.decode("utf-8-sig"))
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            print(f"  请求失败（第 {attempt + 1}/{retries} 次）：{exc}")
            time.sleep(2 + attempt * 2)
    raise last_err


def fetch_page(page):
    """先尝试官网直连（含重试），失败时尝试公共代理。"""
    direct = OFFICIAL_API.format(page=page)
    errors = []
    try:
        return fetch_json(direct)
    except Exception as exc:  # noqa: BLE001
        errors.append(str(exc))
    q = urllib.parse.quote(direct, safe="")
    for tpl in PROXY_TEMPLATES:
        try:
            print(f"  官网直连失败，改用代理：{tpl.split('/')[2]}")
            return fetch_json(tpl.format(q=q), timeout=30, retries=1)
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))
    raise RuntimeError("；".join(errors))


def parse_item(item):
    """把官网接口返回的一条记录转成统一格式，非法数据返回 None。"""
    code = str(item.get("code") or "").strip()
    if not re.fullmatch(r"\d{7}", code):
        return None
    try:
        reds = sorted(int(x) for x in str(item.get("red") or "").split(",") if str(x).strip())
        blue = int(item.get("blue"))
    except (TypeError, ValueError):
        return None
    if len(reds) != 6 or len(set(reds)) != 6 or not all(1 <= r <= 33 for r in reds):
        return None
    if not 1 <= blue <= 16:
        return None
    date_str = re.sub(r"\(.*\)$", "", str(item.get("date") or "")).strip()
    prize = [0] * 7  # 一~六等奖 + 福运奖
    for g in item.get("prizegrades") or []:
        try:
            t = int(g.get("type"))
        except (TypeError, ValueError, AttributeError):
            continue
        if 1 <= t <= 7:
            m = re.search(r"[\d,]+", str(g.get("typemoney") or ""))
            if m:
                prize[t - 1] = int(m.group(0).replace(",", ""))
    line = "{}|{}|{:02d}|{}|{}".format(
        code,
        ",".join("{:02d}".format(r) for r in reds),
        blue,
        date_str,
        ",".join(str(x) for x in prize),
    )
    return code, line


def main():
    if not os.path.exists(INDEX_FILE):
        print(f"找不到 {INDEX_FILE}")
        return 1
    with open(INDEX_FILE, "r", encoding="utf-8", newline="") as fh:
        text = fh.read()

    m = re.search(r"window\.__SSQ_DATA\s*=\s*(\{.*?\n\});", text, re.S)
    if not m:
        print("index.html 中未找到内置数据块 window.__SSQ_DATA")
        return 1
    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError as exc:
        print(f"内置数据块不是合法 JSON：{exc}")
        return 1

    old_draws = list(data.get("draws") or [])
    if not old_draws:
        print("内置数据块没有 draws 记录")
        return 1
    existing = {str(d)[:7] for d in old_draws}
    max_known = max(int(p) for p in existing if re.fullmatch(r"\d{7}", p))
    print(f"页面当前最新：第 {max_known} 期，共 {len(old_draws)} 期")

    new_items = {}
    fetched_any = False
    for page in range(1, 7):
        try:
            obj = fetch_page(page)
        except Exception as exc:  # noqa: BLE001
            print(f"抓取第 {page} 页失败：{exc}")
            break
        results = obj.get("result") if isinstance(obj, dict) else None
        if not results:
            break
        fetched_any = True
        reached_old = False
        for it in results:
            parsed = parse_item(it)
            if not parsed:
                continue
            code, line = parsed
            if int(code) <= max_known or code in existing:
                reached_old = True
                continue
            new_items[code] = line
        if len(results) < 30 or reached_old:
            break

    if not fetched_any:
        print("没能从福彩官网（或代理）取得开奖数据，本次不修改文件")
        return 1
    if not new_items:
        print(f"已是最新：第 {max_known} 期，无需更新")
        return 0

    new_sorted = sorted(new_items.items(), key=lambda kv: int(kv[0]), reverse=True)
    new_lines = [line for _, line in new_sorted]
    merged = new_lines + old_draws

    data["draws"] = merged
    data["count"] = len(merged)
    data["latest"] = new_sorted[0][0]
    data["at"] = datetime.now(CST).strftime("%Y-%m-%d %H:%M")

    # 校验：记录数一致、格式正确、期号不重复、旧记录原样保留
    codes = [d[:7] for d in merged]
    assert data["count"] == len(merged) == len(set(codes)), "期号数量校验失败"
    assert merged[len(new_lines):] == old_draws, "旧记录被意外改动"
    for line in new_lines:
        assert re.fullmatch(r"\d{7}\|\d{2}(,\d{2}){5}\|\d{2}\|\d{4}-\d{2}-\d{2}\|\d+(,\d+){6}", line), f"新记录格式异常：{line}"

    body = "window.__SSQ_DATA = " + json.dumps(data, ensure_ascii=False, indent=2) + ";"
    if "\r\n" in text:
        body = body.replace("\n", "\r\n")
    new_text = text[: m.start()] + body + text[m.end() :]

    tmp = INDEX_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(new_text)
    os.replace(tmp, INDEX_FILE)

    print(
        "更新成功：新增 {} 期（{}），最新期号 {}，共 {} 期".format(
            len(new_lines), ", ".join(c for c, _ in new_sorted), data["latest"], data["count"]
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())