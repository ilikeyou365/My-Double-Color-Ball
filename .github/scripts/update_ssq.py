#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
双色球开奖数据自动更新脚本（供 GitHub Actions 定时调用）

做什么：
  1. 读取仓库里的 index.html，解析页面内置的 window.__SSQ_DATA 数据块；
  2. 获取比当前最新期号更新的期次（通常是最新一期）：
       · 优先：福彩官网开奖接口（数据最全，含全部奖级奖金）；
       · 兜底：官网对海外 IP 返回 403 时，改用 500 彩票网历史开奖页
         （取一、二等奖单注奖金，三~六等奖为固定奖 3000/200/10/5，福运奖记 0）；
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
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

INDEX_FILE = os.environ.get("SSQ_INDEX_FILE", "index.html")
SOURCE_MODE = os.environ.get("SSQ_SOURCE", "auto").strip().lower()  # auto / official / 500

OFFICIAL_API = (
    "https://www.cwl.gov.cn/cwl_admin/front/cwlkj/search/kjxx/findDrawNotice"
    "?name=ssq&pageNo={page}&pageSize=30&systemType=PC"
)
CWL_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.cwl.gov.cn/ygkj/wqkjgg/ssq/",
    "Accept": "application/json, text/plain, */*",
}
WEB_500_RECENT = "https://datachart.500.com/ssq/history/newinc/history.php?limit=30&sort=0"
WEB_500_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://datachart.500.com/ssq/history/history.shtml",
}
FIXED_PRIZE_3_TO_6 = [3000, 200, 10, 5]  # 三、四、五、六等奖为固定奖
CST = timezone(timedelta(hours=8))


def http_get(url, headers, timeout=20, retries=3):
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            print(f"  请求失败（第 {attempt + 1}/{retries} 次）：{exc}")
            if attempt < retries - 1:
                time.sleep(2 + attempt * 2)
    raise last_err


def fmt_line(code, reds, blue, date_str, prize):
    return "{}|{}|{:02d}|{}|{}".format(
        code,
        ",".join("{:02d}".format(int(r)) for r in reds),
        int(blue),
        date_str,
        ",".join(str(int(x)) for x in prize),
    )


# ---------------- 数据源 1：福彩官网接口 ----------------
def parse_official_item(item):
    """把官网接口返回的一条记录转成 (期号, 统一格式行)，非法数据返回 None。"""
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
    return code, fmt_line(code, reds, blue, date_str, prize)


def fetch_official_new(max_known, existing):
    """返回 (是否成功取到数据, {期号: 行})。"""
    new_items = {}
    fetched_any = False
    for page in range(1, 7):
        url = OFFICIAL_API.format(page=page)
        try:
            raw = http_get(url, CWL_HEADERS, timeout=20, retries=2)
            obj = json.loads(raw.decode("utf-8-sig"))
        except Exception as exc:  # noqa: BLE001
            print(f"  福彩官网第 {page} 页获取失败：{exc}")
            break
        results = obj.get("result") if isinstance(obj, dict) else None
        if not results:
            break
        fetched_any = True
        reached_old = False
        for it in results:
            parsed = parse_official_item(it)
            if not parsed:
                continue
            code, line = parsed
            if int(code) <= max_known or code in existing:
                reached_old = True
                continue
            new_items[code] = line
        if len(results) < 30 or reached_old:
            break
    return fetched_any, new_items


# ---------------- 数据源 2：500 彩票网历史开奖页（官网被墙时兜底） ----------------
def decode_html(raw):
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def to_int(text):
    m = re.search(r"-?[\d,]+", str(text or ""))
    if not m:
        return 0
    try:
        return int(m.group(0).replace(",", ""))
    except ValueError:
        return 0


def expand_issue(code):
    """500 彩票网的 5 位期号（如 26145）转成 7 位（2026145）。"""
    code = str(code or "").strip()
    if re.fullmatch(r"\d{7}", code):
        return code
    if re.fullmatch(r"\d{5}", code):
        return "20" + code[:2] + code[2:]
    return ""


def fetch_500_new(max_known):
    """返回 (是否成功取到数据, {期号: 行})。"""
    try:
        raw = http_get(WEB_500_RECENT, WEB_500_HEADERS, timeout=25, retries=3)
    except Exception as exc:  # noqa: BLE001
        print(f"  500 彩票网获取失败：{exc}")
        return False, {}
    html = decode_html(raw)
    m = re.search(r'<tbody[^>]*id="tdata"[^>]*>(.*?)</tbody>', html, re.S | re.I)
    body = m.group(1) if m else html
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", body, re.S | re.I)
    new_items = {}
    parsed_rows = 0
    for row in rows:
        row = re.sub(r"<!--.*?-->", "", row, flags=re.S)  # 去掉注释里的占位单元格
        cells = [re.sub(r"<[^>]+>", "", c).replace("&nbsp;", " ").strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S | re.I)]
        if len(cells) < 16:
            continue
        code = expand_issue(cells[0])
        if not code:
            continue
        try:
            reds = [int(cells[i]) for i in range(1, 7)]
            blue = int(cells[7])
        except ValueError:
            continue
        if len(set(reds)) != 6 or not all(1 <= r <= 33 for r in reds) or not 1 <= blue <= 16:
            continue
        date_str = cells[15]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
            continue
        parsed_rows += 1
        if int(code) <= max_known:
            continue
        prize_first = to_int(cells[11])   # 一等奖单注奖金
        prize_second = to_int(cells[13])  # 二等奖单注奖金
        prize = [prize_first, prize_second] + FIXED_PRIZE_3_TO_6 + [0]
        new_items[code] = fmt_line(code, sorted(reds), blue, date_str, prize)
    return parsed_rows > 0, new_items


# ---------------- 主流程 ----------------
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
    source_used = ""
    if SOURCE_MODE in ("auto", "official"):
        ok, items = fetch_official_new(max_known, existing)
        if ok:
            source_used = "福彩官网"
            new_items = items
        else:
            print("福彩官网接口本次不可用")
    if not source_used and SOURCE_MODE in ("auto", "500"):
        print("尝试备用数据源：500 彩票网")
        ok, items = fetch_500_new(max_known)
        if ok:
            source_used = "500彩票网"
            new_items = items
        else:
            print("500 彩票网也获取失败")

    if not source_used:
        print("所有数据源均获取失败，本次不修改文件")
        return 1
    print(f"数据来源：{source_used}")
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
        assert re.fullmatch(
            r"\d{7}\|\d{2}(,\d{2}){5}\|\d{2}\|\d{4}-\d{2}-\d{2}\|\d+(,\d+){6}", line
        ), f"新记录格式异常：{line}"

    body = "window.__SSQ_DATA = " + json.dumps(data, ensure_ascii=False, indent=2) + ";"
    if "\r\n" in text:
        body = body.replace("\n", "\r\n")
    new_text = text[: m.start()] + body + text[m.end() :]

    tmp = INDEX_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(new_text)
    os.replace(tmp, INDEX_FILE)

    print(
        "更新成功：新增 {} 期（{}），最新期号 {}，共 {} 期；新记录：{}".format(
            len(new_lines), ", ".join(c for c, _ in new_sorted), data["latest"], data["count"], new_lines[0]
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())