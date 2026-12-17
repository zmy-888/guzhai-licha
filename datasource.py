# -*- coding: utf-8 -*-
"""数据抓取、口径计算与缓存管理。

数据口径
--------
* 沪深300：直接使用乐咕乐股官方「股债利差」（1/市盈率口径）。
* 上证50 / 中证500：乐咕乐股的日线PE仅向会员开放，因此使用中证指数官方
  日线滚动市盈率，并用乐咕乐股月度同口径 PE 做锚点校准，得到日频估算。
  最新交易日会落在乐咕月度数据的锚点上，故最新值与该口径一致。
* 上证100：乐咕暂无该指数月度校准数据，直接采用中证指数官方日线滚动市盈率
  与10年期国债收益率计算，口径与上证50/中证500的原始PE一致。
* 10年期国债收益率：东方财富数据中心。
* 盘中估算：用最新官方PE、最新官方指数收盘点位与实时指数点位等比推算。

仅使用 Python 标准库，方便打包为单文件 Windows 程序。
"""
from __future__ import annotations

import hashlib
import http.cookiejar
import json
import logging
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from bisect import bisect_left, bisect_right
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

CST = timezone(timedelta(hours=8))
APP_NAME = "股债利差"
APP_ID = "guzhai-licha"
VERSION = "1.2.0"

LOG = logging.getLogger("guzhai.data")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)

INDEX_META: List[Dict[str, str]] = [
    {
        "id": "hs300",
        "name": "沪深300",
        "code": "000300.SH",
        "csindex": "000300",
        "legu": "000300.SH",
        "secid": "1.000300",
        "short": "沪深300",
    },
    {
        "id": "sz50",
        "name": "上证50",
        "code": "000016.SH",
        "csindex": "000016",
        "legu": "000016.SH",
        "secid": "1.000016",
        "short": "上证50",
    },
    {
        "id": "zz500",
        "name": "中证500",
        "code": "000905.SH",
        "csindex": "000905",
        "legu": "000905.SH",
        "secid": "1.000905",
        "short": "中证500",
    },
    {
        "id": "sz100",
        "name": "上证100",
        "code": "000132.SH",
        "csindex": "000132",
        "legu": "",
        "secid": "1.000132",
        "short": "上证100",
        "calibrate": False,
    },
]

URLS = {
    "legu": "https://legulegu.com",
    "legu_ebs_page": "https://legulegu.com/stockdata/equity-bond-spread",
    "legu_pe_page": "https://legulegu.com/stockdata/hs300-ttm-lyr",
    "csindex_perf": "https://www.csindex.com.cn/csindex-home/perf/index-perf",
    "eastmoney_data": "https://datacenter.eastmoney.com/api/data/get",
    "eastmoney_quote": "https://push2.eastmoney.com/api/qt/ulist.np/get",
    "csindex_home": "https://www.csindex.com.cn/",
    "legu_spread_url": "https://legulegu.com/stockdata/equity-bond-spread",
    "legu_pe_url": "https://legulegu.com/stockdata/hs300-ttm-lyr",
    "bond_url": "https://data.eastmoney.com/cjsj/zmgzsyl.html",
    "quote_url": "https://quote.eastmoney.com/",
}

SOURCE_DEFS = [
    {
        "key": "legu_spread",
        "name": "乐咕乐股 · 股债利差",
        "url": URLS["legu_spread_url"],
        "note": "沪深300官方1/市盈率口径日线",
    },
    {
        "key": "legu_monthly",
        "name": "乐咕乐股 · 指数PE（月度）",
        "url": URLS["legu_pe_url"],
        "note": "用于上证50、中证500的同口径校准",
    },
    {
        "key": "csindex",
        "name": "中证指数 · 日线行情与滚动PE",
        "url": URLS["csindex_home"],
        "note": "官方指数收盘点位与滚动市盈率",
    },
    {
        "key": "bond",
        "name": "东方财富 · 10年期国债收益率",
        "url": URLS["bond_url"],
        "note": "中国10年期国债到期收益率",
    },
    {
        "key": "quotes",
        "name": "指数实时行情（多源）",
        "url": URLS["quote_url"],
        "note": "东方财富优先，腾讯 / 新浪备用；交易时段盘中估算使用",
    },
]

MONTH_WINDOWS = [12, 24, 30, 36, 60]
DEFAULT_WINDOW = 30

# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


class FetchError(RuntimeError):
    """数据源请求失败。"""


def now_cst() -> datetime:
    return datetime.now(CST)


def iso_now(now: Optional[datetime] = None) -> str:
    return (now or now_cst()).astimezone(CST).isoformat(timespec="seconds")


def _to_float(value: Any) -> Optional[float]:
    if value is None or value == "" or value == "-":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _iso_date(value: str) -> str:
    raw = str(value or "").strip()
    if len(raw) == 8 and raw.isdigit():
        return f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
    return raw[:10]


def _dedupe(rows: Iterable[Dict[str, Any]], key: str = "date") -> List[Dict[str, Any]]:
    seen: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        value = row.get(key)
        if value:
            seen[str(value)] = row
    return [seen[k] for k in sorted(seen)]


def _headers(referer: Optional[str] = None, accept: str = "*/*") -> Dict[str, str]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": accept,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.7",
    }
    if referer:
        headers["Referer"] = referer
    return headers


def _request(
    url: str,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 25,
    retries: int = 2,
    backoff: float = 1.2,
    opener: Optional[urllib.request.OpenerDirector] = None,
) -> bytes:
    """GET 一个 URL，带有限重试。失败抛出 FetchError。"""
    req_headers = _headers()
    if headers:
        req_headers.update(headers)
    op = opener or urllib.request.build_opener()
    last_error = "未知错误"
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=req_headers)
            with op.open(req, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", "replace")[:240].replace("\n", " ")
            except Exception:
                pass
            last_error = f"HTTP {exc.code} {body}".strip()
            if exc.code in (400, 401, 403, 404):
                break
        except Exception as exc:  # noqa: BLE001 - 网络异常类型较多
            last_error = f"{type(exc).__name__}: {exc}"
        if attempt < retries:
            time.sleep(backoff * (attempt + 1))
    raise FetchError(f"{url.split('?')[0]} 请求失败（{last_error}）")


def _get_json(
    url: str,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 25,
    retries: int = 2,
) -> Dict[str, Any]:
    raw = _request(url, headers=headers, timeout=timeout, retries=retries)
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise FetchError(f"返回内容不是有效 JSON：{exc}") from exc
    if not isinstance(obj, dict):
        raise FetchError("返回内容格式异常")
    return obj


# ---------------------------------------------------------------------------
# 乐咕乐股
# ---------------------------------------------------------------------------


class LeguClient:
    """带 Cookie 会话的乐咕接口客户端。

    乐咕的数据接口要求先访问一次页面拿到会话 Cookie，并携带当日 MD5 token。
    token 为当日日期 YYYY-MM-DD 的 MD5；会话失效时自动重建并重试一次。
    """

    def __init__(self, timeout: int = 25) -> None:
        self.timeout = timeout
        self._opener: Optional[urllib.request.OpenerDirector] = None
        self._cookies: Optional[http.cookiejar.CookieJar] = None

    def _new_session(self) -> None:
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        # 先访问页面，拿到 JSESSIONID / acw_tc 等会话 Cookie。
        req = urllib.request.Request(
            URLS["legu_ebs_page"],
            headers=_headers(referer=URLS["legu"], accept="text/html,application/xhtml+xml"),
        )
        with opener.open(req, timeout=self.timeout) as response:
            response.read()
        self._opener = opener
        self._cookies = jar

    def get_json(
        self,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        referer: Optional[str] = None,
    ) -> Dict[str, Any]:
        last_error = "未知错误"
        for attempt in range(2):
            try:
                if self._opener is None:
                    self._new_session()
                token = hashlib.md5(now_cst().date().isoformat().encode("utf-8")).hexdigest()
                query = urllib.parse.urlencode({**(params or {}), "token": token})
                url = f"{URLS['legu']}{path}?{query}"
                req = urllib.request.Request(
                    url,
                    headers=_headers(referer=referer or URLS["legu"], accept="application/json, text/plain, */*"),
                )
                assert self._opener is not None
                with self._opener.open(req, timeout=self.timeout) as response:
                    raw = response.read()
                obj = json.loads(raw.decode("utf-8"))
                if isinstance(obj, dict) and obj.get("error"):
                    raise FetchError(str(obj.get("message") or obj.get("error")))
                return obj
            except urllib.error.HTTPError as exc:
                last_error = f"HTTP {exc.code}"
                if exc.code == 401 and attempt == 0:
                    # 会话过期：重建会话再试一次。
                    self._opener = None
                    time.sleep(0.8)
                    continue
                break
            except Exception as exc:  # noqa: BLE001
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt == 0:
                    self._opener = None
                    time.sleep(0.8)
                    continue
                break
        raise FetchError(f"乐咕接口 {path} 请求失败（{last_error}）")


def _parse_legu_spread(obj: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows = []
    for item in obj.get("data") or []:
        day = _iso_date(item.get("date"))
        spread = _to_float(item.get("peSpread"))
        close = _to_float(item.get("close"))
        if day and spread is not None and close is not None:
            rows.append({"date": day, "spread": round(spread, 6), "close": round(close, 2)})
    return _dedupe(rows)


def _parse_legu_monthly(obj: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows = []
    for item in obj.get("data") or []:
        day = _iso_date(item.get("date"))
        pe = _to_float(item.get("addTtmPe"))
        close = _to_float(item.get("close"))
        if day and pe is not None and pe > 0 and close is not None:
            rows.append({"date": day, "pe": round(pe, 4), "close": round(close, 2)})
    return _dedupe(rows)


def fetch_legulegu() -> Dict[str, Any]:
    """返回乐咕两部分更新结果；单部分失败不影响另一部分。"""
    updates: Dict[str, Any] = {}
    errors: Dict[str, str] = {}
    try:
        client = LeguClient()
        try:
            obj = client.get_json(
                "/api/stockdata/equity-bond-spread",
                {"code": "000300.SH"},
                referer=URLS["legu_spread_url"],
            )
            rows = _parse_legu_spread(obj)
            if rows:
                updates["legu_spread"] = rows
            else:
                errors["legu_spread"] = "接口返回空数据"
        except Exception as exc:  # noqa: BLE001
            errors["legu_spread"] = str(exc)

        monthly: Dict[str, List[Dict[str, Any]]] = {}
        monthly_errors: List[str] = []
        for meta in INDEX_META:
            if not meta.get("legu") or not meta.get("calibrate", True):
                continue
            try:
                obj = client.get_json(
                    "/api/stockdata/index-basic-pe",
                    {"indexCode": meta["legu"], "freq": "day"},
                    referer=URLS["legu_pe_url"],
                )
                rows = _parse_legu_monthly(obj)
                if rows:
                    monthly[meta["id"]] = rows
                else:
                    monthly_errors.append(f"{meta['name']}返回空数据")
            except Exception as exc:  # noqa: BLE001
                monthly_errors.append(f"{meta['name']}：{exc}")
        if monthly:
            updates["legu_monthly"] = monthly
        if monthly_errors:
            errors["legu_monthly"] = "；".join(monthly_errors)
    except Exception as exc:  # noqa: BLE001
        errors.setdefault("legu_spread", str(exc))
        errors.setdefault("legu_monthly", str(exc))
    return {"updates": updates, "errors": errors}


# ---------------------------------------------------------------------------
# 中证指数
# ---------------------------------------------------------------------------


def _parse_csindex(obj: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows = []
    for item in obj.get("data") or []:
        day = _iso_date(item.get("tradeDate"))
        close = _to_float(item.get("close"))
        pe = _to_float(item.get("peg"))
        if not day or close is None or close <= 0:
            continue
        rows.append(
            {
                "date": day,
                "close": round(close, 2),
                "pe": round(pe, 4) if pe is not None and pe > 0 else None,
            }
        )
    return _dedupe(rows)


def fetch_csindex_updates(raw: Dict[str, Any]) -> Dict[str, Any]:
    """按指数增量抓取中证指数日线，已存在则从最后日期前 20 天开始。"""
    today = now_cst().date()
    existing_all = raw.get("csindex") or {}
    updates: Dict[str, List[Dict[str, Any]]] = {}
    errors: Dict[str, str] = {}

    def fetch_one(meta: Dict[str, str]) -> Tuple[str, List[Dict[str, Any]]]:
        old_rows = existing_all.get(meta["id"]) or []
        if len(old_rows) > 500:
            try:
                last_day = date.fromisoformat(old_rows[-1]["date"])
                start = last_day - timedelta(days=20)
            except Exception:
                start = date(2011, 6, 1)
        else:
            start = date(2011, 6, 1)
        params = {
            "indexCode": meta["csindex"],
            "startDate": start.strftime("%Y%m%d"),
            "endDate": today.strftime("%Y%m%d"),
        }
        url = URLS["csindex_perf"] + "?" + urllib.parse.urlencode(params)
        obj = _get_json(
            url,
            headers=_headers(referer=URLS["csindex_home"], accept="application/json, text/plain, */*"),
            timeout=45,
            retries=3,
        )
        if obj.get("success") is False:
            raise FetchError(str(obj.get("msg") or "中证指数接口返回失败"))
        rows = _parse_csindex(obj)
        if not rows:
            raise FetchError("中证指数接口返回空数据")
        # 与旧数据合并：新数据覆盖区间内同日数据，区间外保留旧数据。
        merged = {row["date"]: row for row in old_rows}
        for row in rows:
            merged[row["date"]] = row
        return meta["id"], [merged[k] for k in sorted(merged)]

    # 各指数并行获取，缩短刷新耗时。
    with ThreadPoolExecutor(max_workers=max(1, len(INDEX_META))) as pool:
        futures = {pool.submit(fetch_one, meta): meta for meta in INDEX_META}
        for future, meta in futures.items():
            try:
                key, rows = future.result()
                updates[key] = rows
            except Exception as exc:  # noqa: BLE001
                errors[meta["id"]] = str(exc)
    return {"updates": updates, "errors": errors}


# ---------------------------------------------------------------------------
# 东方财富：10年期国债收益率
# ---------------------------------------------------------------------------


def fetch_bond_history(history: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """抓取中国10年期国债收益率历史，已有缓存时只补最近 30 天。"""
    today = now_cst().date()
    existing = history or []
    full = True
    start = date(2005, 1, 1)
    if existing and len(existing) > 2000:
        try:
            first_day = date.fromisoformat(existing[0]["date"])
            last_day = date.fromisoformat(existing[-1]["date"])
            gap = (today - last_day).days
            if first_day <= date(2005, 1, 10) and gap <= 20:
                full = False
                start = max(date(2005, 1, 1), last_day - timedelta(days=30))
        except Exception:
            full = True
    filter_expr = f"(SOLAR_DATE>='{start.isoformat()}')"
    params = {
        "type": "RPTA_WEB_TREASURYYIELD",
        "sty": "ALL",
        "st": "SOLAR_DATE",
        "sr": "-1",
        "token": "894050c76af8597a853f5b408b759f5d",
        "filter": filter_expr,
    }
    rows: List[Dict[str, Any]] = []
    page = 1
    pages = 1
    while page <= pages and page <= 40:
        q = dict(params, p=page, ps=500, pageNo=page, pageNum=page)
        url = URLS["eastmoney_data"] + "?" + urllib.parse.urlencode(q)
        obj = _get_json(
            url,
            headers=_headers(referer=URLS["bond_url"], accept="application/json, text/plain, */*"),
            timeout=30,
            retries=2,
        )
        result = obj.get("result") or {}
        data = result.get("data") or []
        if not data:
            break
        for item in data:
            day = _iso_date(item.get("SOLAR_DATE"))
            value = _to_float(item.get("EMM00166466"))
            if day and value is not None and 0 < value < 20:
                rows.append({"date": day, "yield": round(value, 4)})
        pages = int(result.get("pages") or 1)
        page += 1
    if not rows:
        raise FetchError("东方财富国债收益率接口返回空数据")
    merged = {row["date"]: row for row in existing}
    for row in rows:
        merged[row["date"]] = row
    out = [merged[k] for k in sorted(merged)]
    if len(out) < 100:
        raise FetchError("国债收益率历史数据过短")
    LOG.info("国债收益率：本次抓取 %s 行，合并后 %s 行（%s ~ %s）", len(rows), len(out), out[0]["date"], out[-1]["date"])
    return out


# ---------------------------------------------------------------------------
# 指数实时行情（东方财富优先，腾讯 / 新浪备用）
# ---------------------------------------------------------------------------

_QUOTE_PREFERRED = "eastmoney"


def _fetch_quotes_eastmoney() -> Dict[str, Dict[str, Any]]:
    fields = "f2,f3,f4,f12,f14,f15,f16,f17,f18,f124"
    query = urllib.parse.urlencode(
        {"secids": ",".join(m["secid"] for m in INDEX_META), "fields": fields}
    )
    url = URLS["eastmoney_quote"] + "?" + query
    obj = _get_json(
        url,
        headers=_headers(referer=URLS["quote_url"], accept="application/json, text/plain, */*"),
        timeout=10,
        retries=1,
    )
    diff = ((obj.get("data") or {}).get("diff")) or []
    quotes: Dict[str, Dict[str, Any]] = {}
    for item in diff:
        code = str(item.get("f12") or "")
        price = _to_float(item.get("f2"))
        pct = _to_float(item.get("f3"))
        stamp = _to_float(item.get("f124"))
        if not code or price is None or price <= 0:
            continue
        moment = None
        if stamp:
            try:
                moment = datetime.fromtimestamp(int(stamp), CST)
            except Exception:
                moment = None
        quotes[code] = {
            "code": code,
            "price": round(price / 100.0, 2),
            "change_pct": round(pct / 100.0, 2) if pct is not None else None,
            "timestamp": int(stamp) if stamp else None,
            "time": moment.isoformat(timespec="seconds") if moment else None,
            "date": moment.date().isoformat() if moment else None,
        }
    if len(quotes) < len(INDEX_META):
        raise FetchError("东方财富实时行情返回不完整")
    return quotes


def _fetch_quotes_tencent() -> Dict[str, Dict[str, Any]]:
    """腾讯行情：qt.gtimg.cn，返回带时间戳的指数最新价。"""
    symbols = ",".join("sh" + meta["csindex"] for meta in INDEX_META)
    url = "https://qt.gtimg.cn/q=" + symbols
    raw = _request(url, headers=_headers(referer="https://gu.qq.com/"), timeout=10, retries=2)
    text = raw.decode("gbk", "replace")
    quotes: Dict[str, Dict[str, Any]] = {}
    for match in re.finditer(r'v_sh(\d{6})="([^"]*)"', text):
        code = match.group(1)
        fields = match.group(2).split("~")
        if len(fields) < 33:
            continue
        price = _to_float(fields[3])
        pct = _to_float(fields[32])
        prev_close = _to_float(fields[4])
        if price is None or price <= 0:
            continue
        moment = None
        stamp_match = re.search(r"~(\d{14})~", match.group(2))
        if stamp_match:
            try:
                moment = datetime.strptime(stamp_match.group(1), "%Y%m%d%H%M%S").replace(tzinfo=CST)
            except Exception:
                moment = None
        if pct is None and prev_close and prev_close > 0:
            pct = (price / prev_close - 1.0) * 100.0
        quotes[code] = {
            "code": code,
            "price": round(price, 2),
            "change_pct": round(pct, 2) if pct is not None else None,
            "timestamp": int(moment.timestamp()) if moment else None,
            "time": moment.isoformat(timespec="seconds") if moment else None,
            "date": moment.date().isoformat() if moment else None,
        }
    if len(quotes) < len(INDEX_META):
        raise FetchError("腾讯实时行情返回不完整")
    return quotes


def _fetch_quotes_sina() -> Dict[str, Dict[str, Any]]:
    """新浪行情备用：不含逐笔时间，使用抓取时刻作为行情时间。"""
    symbols = ",".join("s_sh" + meta["csindex"] for meta in INDEX_META)
    url = "https://hq.sinajs.cn/list=" + symbols
    raw = _request(
        url,
        headers=_headers(referer="https://finance.sina.com.cn/", accept="*/*"),
        timeout=10,
        retries=2,
    )
    text = raw.decode("gbk", "replace")
    now = now_cst()
    quotes: Dict[str, Dict[str, Any]] = {}
    for match in re.finditer(r'hq_str_s_sh(\d{6})="([^"]*)"', text):
        code = match.group(1)
        fields = match.group(2).split(",")
        if len(fields) < 4:
            continue
        price = _to_float(fields[1])
        pct = _to_float(fields[3])
        if price is None or price <= 0:
            continue
        quotes[code] = {
            "code": code,
            "price": round(price, 2),
            "change_pct": round(pct, 2) if pct is not None else None,
            "timestamp": int(now.timestamp()),
            "time": now.isoformat(timespec="seconds"),
            "date": now.date().isoformat(),
        }
    if len(quotes) < len(INDEX_META):
        raise FetchError("新浪实时行情返回不完整")
    return quotes


def fetch_quotes() -> Dict[str, Dict[str, Any]]:
    """依次尝试多个行情源；东方财富失败后自动切换到腾讯，避免持续超时。"""
    global _QUOTE_PREFERRED
    providers = [
        ("eastmoney", _fetch_quotes_eastmoney),
        ("tencent", _fetch_quotes_tencent),
        ("sina", _fetch_quotes_sina),
    ]
    if _QUOTE_PREFERRED != "eastmoney":
        providers.sort(key=lambda item: 0 if item[0] == _QUOTE_PREFERRED else 1)
    errors: List[str] = []
    for name, func in providers:
        try:
            quotes = func()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{name}: {exc}")
            continue
        if quotes:
            if name != "eastmoney":
                _QUOTE_PREFERRED = name
            LOG.info("实时行情来源：%s", name)
            return quotes
    raise FetchError("实时行情全部失败（" + "；".join(errors) + "）")


# ---------------------------------------------------------------------------
# 计算
# ---------------------------------------------------------------------------

RAW_KEYS = ("legu_spread", "legu_monthly", "csindex", "bond")
SOURCE_KEYS = [item["key"] for item in SOURCE_DEFS]


def empty_raw() -> Dict[str, Any]:
    return {"legu_spread": [], "legu_monthly": {}, "csindex": {}, "bond": []}


def default_source_status() -> Dict[str, Dict[str, Any]]:
    return {
        key: {
            "status": "unknown",
            "data_date": None,
            "last_success": None,
            "last_attempt": None,
            "message": "",
        }
        for key in SOURCE_KEYS
    }


def _yield_map(raw: Dict[str, Any]) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for row in raw.get("bond") or []:
        day = row.get("date")
        value = _to_float(row.get("yield"))
        if day and value is not None and 0 < value < 20:
            out[day] = value
    return out


def _nearest_csi_row(
    by_date: Dict[str, Dict[str, Any]],
    sorted_dates: List[str],
    target: str,
    max_days: int = 7,
) -> Optional[Dict[str, Any]]:
    if target in by_date:
        return by_date[target]
    try:
        target_day = date.fromisoformat(target)
    except Exception:
        return None
    pos = bisect_left(sorted_dates, target)
    candidates = []
    for idx in (pos - 1, pos):
        if 0 <= idx < len(sorted_dates):
            try:
                diff = abs((date.fromisoformat(sorted_dates[idx]) - target_day).days)
            except Exception:
                continue
            if diff <= max_days:
                candidates.append((diff, sorted_dates[idx]))
    if not candidates:
        return None
    candidates.sort()
    return by_date[candidates[0][1]]


def _calibrated_series(raw: Dict[str, Any], index_id: str, ymap: Dict[str, float]) -> Tuple[List[List[Any]], bool, int]:
    """中证指数PE + 乐咕月度PE锚点校准，输出 [date, spread%, close, pe, yield%]。"""
    csi_rows = [
        row
        for row in (raw.get("csindex") or {}).get(index_id, [])
        if row.get("date") and row.get("close") and row.get("pe") and row["pe"] > 0
    ]
    if not csi_rows:
        return [], False, 0

    csi_by_date = {row["date"]: row for row in csi_rows}
    csi_dates = sorted(csi_by_date)
    anchors: Dict[str, float] = {}
    for row in (raw.get("legu_monthly") or {}).get(index_id, []):
        target = row.get("date")
        legu_pe = _to_float(row.get("pe"))
        if not target or not legu_pe or legu_pe <= 0:
            continue
        match = _nearest_csi_row(csi_by_date, csi_dates, target)
        if not match:
            continue
        csi_pe = _to_float(match.get("pe"))
        if not csi_pe or csi_pe <= 0:
            continue
        factor = legu_pe / csi_pe
        if 0.2 <= factor <= 5.0:
            anchors[match["date"]] = factor

    anchor_dates = sorted(anchors)
    anchor_ord = [date.fromisoformat(d).toordinal() for d in anchor_dates]
    anchor_factors = [anchors[d] for d in anchor_dates]
    calibrated = bool(anchor_dates)

    def factor_at(day: str) -> float:
        if not calibrated:
            return 1.0
        ordinal = date.fromisoformat(day).toordinal()
        if ordinal <= anchor_ord[0]:
            return anchor_factors[0]
        if ordinal >= anchor_ord[-1]:
            return anchor_factors[-1]
        pos = bisect_right(anchor_ord, ordinal) - 1
        left_o, right_o = anchor_ord[pos], anchor_ord[pos + 1]
        left_f, right_f = anchor_factors[pos], anchor_factors[pos + 1]
        if right_o == left_o:
            return right_f
        ratio = (ordinal - left_o) / (right_o - left_o)
        return left_f + (right_f - left_f) * ratio

    series: List[List[Any]] = []
    for row in csi_rows:
        day = row["date"]
        y = ymap.get(day)
        if y is None:
            continue
        pe = row["pe"] * factor_at(day)
        if pe <= 0:
            continue
        spread = 100.0 / pe - y
        series.append(
            [
                day,
                round(spread, 4),
                round(row["close"], 2),
                round(pe, 2),
                round(y, 4),
            ]
        )
    return series, calibrated, len(anchor_dates)


def _official_hs300_series(raw: Dict[str, Any], ymap: Dict[str, float]) -> List[List[Any]]:
    series: List[List[Any]] = []
    for row in raw.get("legu_spread") or []:
        day = row.get("date")
        spread_dec = _to_float(row.get("spread"))
        close = _to_float(row.get("close"))
        if not day or spread_dec is None or close is None:
            continue
        y = ymap.get(day)
        if y is None:
            # 极少数情况下用乐咕月度PE与官方利差反推当日国债收益率。
            monthly = (raw.get("legu_monthly") or {}).get("hs300") or []
            for m in reversed(monthly):
                if m.get("date") == day and m.get("pe"):
                    y = 100.0 / float(m["pe"]) - spread_dec * 100.0
                    if not (0 < y < 20):
                        y = None
                    else:
                        ymap[day] = y
                    break
        if y is None:
            continue
        spread_pct = spread_dec * 100.0
        denom = spread_pct + y
        pe = 100.0 / denom if denom > 0 else None
        series.append(
            [
                day,
                round(spread_pct, 4),
                round(close, 2),
                round(pe, 2) if pe is not None else None,
                round(y, 4),
            ]
        )
    return series


def _csi_latest_valid(raw: Dict[str, Any], index_id: str) -> Optional[str]:
    dates = [
        row["date"]
        for row in (raw.get("csindex") or {}).get(index_id, [])
        if row.get("date") and row.get("pe") and row.get("close")
    ]
    return max(dates) if dates else None


def _latest_metrics(series: List[List[Any]]) -> Dict[str, Any]:
    last = series[-1]
    def change(offset: int) -> Optional[float]:
        idx = len(series) - 1 - offset
        if idx < 0:
            return None
        return round(last[1] - series[idx][1], 4)

    pe = last[3]
    return {
        "date": last[0],
        "spread": last[1],
        "close": last[2],
        "pe": pe,
        "yield": last[4],
        "earnings_yield": round(100.0 / pe, 4) if pe else None,
        "change_1d": change(1),
        "change_5d": change(5),
        "change_20d": change(20),
    }


def build_official(raw: Dict[str, Any]) -> Dict[str, Any]:
    """从原始数据构建三只指数的官方日线序列。"""
    ymap = _yield_map(raw)
    warnings: List[str] = []
    indices: List[Dict[str, Any]] = []

    for meta in INDEX_META:
        index_id = meta["id"]
        calibrated = False
        anchors = 0
        source = ""
        source_short = ""
        card_source = ""
        notes: List[str] = []

        if index_id == "hs300" and (raw.get("legu_spread") or []):
            series = _official_hs300_series(raw, ymap)
            source = "乐咕乐股 · 官方股债利差"
            source_short = "乐咕乐股官方"
            card_source = "乐咕官方"
            notes.append("沪深300直接采用乐咕乐股官方股债利差（1/市盈率口径）。")
            if not series:
                warnings.append("沪深300官方利差序列为空，尝试使用中证指数PE备用口径。")
                series, calibrated, anchors = _calibrated_series(raw, index_id, ymap)
                if series:
                    source = "中证指数官方PE · 备用口径"
                    source_short = "中证指数备用"
                    card_source = "中证备用"
                    notes = ["乐咕官方数据缺失，暂用中证指数官方滚动市盈率与10年期国债收益率计算。"]
            else:
                # 乐咕接口偶发超时/未更新时，用中证指数日线 + 乐咕月度校准延续最新交易日，
                # 历史段仍保留乐咕官方数据。
                csi_latest = _csi_latest_valid(raw, index_id)
                if csi_latest and csi_latest > series[-1][0]:
                    fallback, fb_cal, fb_anchors = _calibrated_series(raw, index_id, ymap)
                    if fallback and fallback[-1][0] > series[-1][0]:
                        cutoff = series[-1][0]
                        series = series + [row for row in fallback if row[0] > cutoff]
                        source = "乐咕官方 + 中证指数PE延续（备用）"
                        source_short = "乐咕官方 + 备用延续"
                        card_source = "中证延续"
                        calibrated = fb_cal
                        anchors = fb_anchors
                        notes = [
                            "沪深300历史段采用乐咕乐股官方股债利差；乐咕接口暂未更新时，用中证指数日线PE×乐咕月度校准延续最新交易日。"
                        ]
                        warnings.append("乐咕乐股接口暂时不可用或未更新，沪深300最新交易日由中证指数日线和乐咕月度校准延续。")
                # 检查是否与最近交易日严重脱节（数据源异常时仍保留缓存）。
                latest_day = series[-1][0]
                try:
                    if (now_cst().date() - date.fromisoformat(latest_day)).days > 20:
                        warnings.append(f"沪深300官方数据最新日期为 {latest_day}，可能尚未更新。")
                except Exception:
                    pass
        else:
            series, calibrated, anchors = _calibrated_series(raw, index_id, ymap)
            if index_id == "hs300":
                source = "中证指数官方PE · 备用口径"
                source_short = "中证指数备用"
                card_source = "中证备用"
                notes.append("乐咕官方数据不可用，暂用中证指数官方滚动市盈率与10年期国债收益率计算。")
            elif not meta.get("calibrate", True):
                source = "中证指数官方PE"
                source_short = "中证指数官方"
                card_source = "中证官方"
                notes.append("上证100直接采用中证指数官方日线滚动市盈率与10年期国债收益率计算；乐咕暂无该指数月度校准数据。")
            else:
                source = "中证指数官方PE × 乐咕月度校准"
                source_short = "中证指数 × 乐咕校准"
                card_source = "中证校准"
                notes.append("中证指数官方日线滚动市盈率，按乐咕乐股月度同口径PE校准后计算利差。")
                if not calibrated:
                    warnings.append(
                        f"{meta['name']}缺少乐咕月度校准数据，当前使用中证指数原始PE口径，数值可能略有差异。"
                    )
        if not series:
            warnings.append(f"{meta['name']}暂无可用数据。")

        latest = _latest_metrics(series) if series else None
        indices.append(
            {
                "id": index_id,
                "name": meta["name"],
                "short": meta["short"],
                "code": meta["code"],
                "source": source,
                "source_short": source_short,
                "card_source": card_source,
                "calibrated": calibrated,
                "anchors": anchors,
                "notes": notes,
                "history_start": series[0][0] if series else None,
                "history_end": series[-1][0] if series else None,
                "count": len(series),
                "series": series,
                "latest": latest,
            }
        )

    if not (raw.get("bond") or []):
        warnings.append("10年期国债收益率数据不可用，利差序列可能为空。")
    if not (raw.get("csindex") or {}):
        warnings.append("中证指数日线数据不可用，上证50、中证500与上证100可能无法更新。")
    if not (raw.get("legu_monthly") or {}):
        warnings.append("乐咕乐股月度PE校准数据不可用。")

    bond_rows = raw.get("bond") or []
    bond = {
        "date": bond_rows[-1]["date"] if bond_rows else None,
        "yield": bond_rows[-1]["yield"] if bond_rows else None,
        "source": "东方财富 · 中国10年期国债收益率",
        "url": URLS["bond_url"],
        "first_date": bond_rows[0]["date"] if bond_rows else None,
    }
    return {
        "indices": indices,
        "bond": bond,
        "warnings": list(dict.fromkeys(warnings)),
        "built_at": iso_now(),
    }


# ---------------------------------------------------------------------------
# 市场状态与盘中估算
# ---------------------------------------------------------------------------


def _time_label(state: str) -> str:
    return {
        "weekend": "周末休市",
        "preopen": "未开盘",
        "auction": "集合竞价",
        "holiday": "休市",
        "trading": "交易中",
        "lunch": "午间休市",
        "closed": "已收盘",
    }.get(state, "已收盘")


def market_status(now: datetime, quotes: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    now = now.astimezone(CST)
    today = now.date()
    today_iso = today.isoformat()
    current = now.time()
    quote_dates = [
        q.get("date") for q in (quotes or {}).values() if isinstance(q, dict) and q.get("date")
    ]
    quote_date = max(quote_dates) if quote_dates else None
    quote_times = [q.get("time") for q in (quotes or {}).values() if isinstance(q, dict) and q.get("time")]
    quote_time = max(quote_times) if quote_times else None
    weekday = now.weekday()

    if weekday >= 5:
        state = "weekend"
    elif current < dtime(9, 15):
        state = "preopen"
    elif current < dtime(9, 30):
        state = "auction"
    elif current < dtime(11, 30):
        state = "holiday" if (quote_date and quote_date != today_iso) else "trading"
    elif current < dtime(13, 0):
        state = "holiday" if (quote_date and quote_date != today_iso) else "lunch"
    elif current < dtime(15, 0):
        state = "holiday" if (quote_date and quote_date != today_iso) else "trading"
    else:
        state = "holiday" if (quote_date and quote_date != today_iso) else "closed"

    if state in ("weekend", "holiday"):
        trading_day = False
    elif state == "preopen":
        trading_day = weekday < 5
    else:
        trading_day = quote_date == today_iso if quote_date else weekday < 5

    return {
        "state": state,
        "label": _time_label(state),
        "is_open": state == "trading",
        "is_trading_day": trading_day,
        "quote_date": quote_date,
        "quote_time": quote_time,
        "now": iso_now(now),
        "timezone": "Asia/Shanghai",
    }


def _intraday_estimate(
    index: Dict[str, Any],
    quote: Optional[Dict[str, Any]],
    now: datetime,
    today: date,
) -> Optional[Dict[str, Any]]:
    latest = index.get("latest")
    if not latest or not quote:
        return None
    if now.time() < dtime(9, 30):
        return None
    if quote.get("date") != today.isoformat():
        return None
    try:
        official_day = date.fromisoformat(latest["date"])
    except Exception:
        return None
    if official_day >= today:
        return None
    # 官方数据太旧时不做估算，避免用过期PE放大误差。
    if (today - official_day).days > 7:
        return None
    price = _to_float(quote.get("price"))
    close = _to_float(latest.get("close"))
    pe = _to_float(latest.get("pe"))
    y = _to_float(latest.get("yield"))
    if not price or not close or not pe or not y or close <= 0:
        return None
    if not (0.2 * close <= price <= 5.0 * close):
        return None
    pe_est = pe * (price / close)
    if pe_est <= 0:
        return None
    spread_est = 100.0 / pe_est - y
    kind = "close" if now.time() >= dtime(15, 0) else "intraday"
    return {
        "kind": kind,
        "label": "收盘估算" if kind == "close" else "盘中估算",
        "spread": round(spread_est, 4),
        "pe": round(pe_est, 2),
        "earnings_yield": round(100.0 / pe_est, 4),
        "yield": round(y, 4),
        "price": round(price, 2),
        "change_pct": quote.get("change_pct"),
        "quote_time": quote.get("time"),
        "quote_date": quote.get("date"),
        "official_spread": latest["spread"],
        "official_date": latest["date"],
        "delta": round(spread_est - latest["spread"], 4),
    }


def build_mobile_payload(dash: Dict[str, Any], index_id: str, range_years: int = 10) -> Dict[str, Any]:
    """构建微信手机版接口载荷；本地服务与 GitHub Pages 静态导出共用。"""
    items = dash.get("indices") or []
    if not items:
        raise ValueError("数据尚未准备好")
    selected = next((x for x in items if x["id"] == index_id), None)
    if selected is None:
        raise LookupError("没有这个指数")
    cards = []
    for item in items:
        cards.append(
            {
                "id": item["id"],
                "name": item["name"],
                "code": item["code"],
                "card_source": item.get("card_source") or item.get("source_short") or "",
                "latest": item.get("latest"),
                "intraday": item.get("intraday"),
            }
        )
    series = selected.get("series") or []
    if not series:
        raise ValueError("该指数暂无数据")
    latest_day = datetime.fromisoformat(series[-1][0]).date()
    try:
        cutoff = latest_day.replace(year=latest_day.year - range_years).isoformat()
    except ValueError:
        cutoff = latest_day.replace(year=latest_day.year - range_years, day=28).isoformat()
    trimmed = [row for row in series if row[0] >= cutoff]
    return {
        "app": dash.get("app"),
        "generated_at": dash.get("generated_at"),
        "official_fetched_at": dash.get("official_fetched_at"),
        "refreshing": bool(dash.get("refreshing")),
        "cached": dash.get("cached"),
        "market": dash.get("market"),
        "warnings": dash.get("warnings") or [],
        "cards": cards,
        "selected": {
            "id": selected["id"],
            "name": selected["name"],
            "short": selected.get("short") or selected["name"],
            "code": selected["code"],
            "source": selected.get("source") or "",
            "source_short": selected.get("source_short") or "",
            "history_start": trimmed[0][0] if trimmed else selected.get("history_start"),
            "history_end": selected.get("history_end"),
            "series": trimmed,
        },
        "window_months": 30,
        "range_years": range_years,
    }


def _merge_status(
    old_status: Dict[str, Dict[str, Any]],
    key: str,
    *,
    status: str,
    data_date: Optional[str],
    now_iso: str,
    message: str = "",
) -> Dict[str, Any]:
    old = old_status.get(key) or {}
    if status in ("ok", "partial"):
        return {
            "status": status,
            "data_date": data_date,
            "last_success": now_iso,
            "last_attempt": now_iso,
            "message": message,
        }
    return {
        "status": "error",
        "data_date": data_date if data_date is not None else old.get("data_date"),
        "last_success": old.get("last_success"),
        "last_attempt": now_iso,
        "message": message or old.get("message") or "",
    }


class DataManager:
    """管理缓存、后台刷新与仪表盘快照。线程安全。"""

    def __init__(
        self,
        cache_path: Path,
        fallback_cache_path: Optional[Path] = None,
        offline: bool = False,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.cache_path = Path(cache_path)
        self.fallback_cache_path = Path(fallback_cache_path) if fallback_cache_path else None
        self.offline = offline
        self.now_fn = now_fn or now_cst
        self.lock = threading.RLock()
        self.refresh_lock = threading.Lock()
        self.raw: Dict[str, Any] = empty_raw()
        self.source_status: Dict[str, Dict[str, Any]] = default_source_status()
        self.quotes: Dict[str, Dict[str, Any]] = {}
        self.official: Dict[str, Any] = build_official(self.raw)
        self.refreshing = False
        self.last_attempt_at: Optional[str] = None
        self.official_fetched_at: Optional[str] = None
        self.last_refresh_ok: Optional[bool] = None
        self.saved_at: Optional[str] = None
        self.last_refresh_error: Optional[str] = None
        self._load_cache()

    # ---- 缓存 ----
    def _load_cache(self) -> None:
        loaded = False
        for path in [self.cache_path, self.fallback_cache_path]:
            if path is None:
                continue
            try:
                if not path.exists():
                    continue
                payload = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(payload, dict):
                    continue
                raw = payload.get("raw") or {}
                self.raw = {
                    "legu_spread": raw.get("legu_spread") or [],
                    "legu_monthly": raw.get("legu_monthly") or {},
                    "csindex": raw.get("csindex") or {},
                    "bond": raw.get("bond") or [],
                }
                status = payload.get("source_status") or {}
                merged = default_source_status()
                for key in SOURCE_KEYS:
                    if isinstance(status.get(key), dict):
                        merged[key].update(status[key])
                self.source_status = merged
                self.saved_at = payload.get("saved_at") or payload.get("official_fetched_at")
                self.official_fetched_at = self.saved_at
                self.official = build_official(self.raw)
                loaded = True
                LOG.info("已加载缓存：%s（保存于 %s）", path, self.saved_at)
                break
            except Exception as exc:  # noqa: BLE001
                LOG.warning("读取缓存失败 %s：%s", path, exc)
        if not loaded:
            LOG.info("没有可用缓存，等待首次抓取")
            self.official = build_official(self.raw)

    def _cache_payload(self) -> Dict[str, Any]:
        return {
            "schema": 1,
            "saved_at": self.official_fetched_at,
            "raw": self.raw,
            "source_status": self.source_status,
        }

    def _save_cache(self) -> None:
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self._cache_payload(), ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            os.replace(tmp, self.cache_path)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("写入缓存失败：%s", exc)

    # ---- 刷新 ----
    def _data_date(self, key: str, raw: Dict[str, Any]) -> Optional[str]:
        try:
            if key == "legu_spread":
                rows = raw.get("legu_spread") or []
                return rows[-1]["date"] if rows else None
            if key == "legu_monthly":
                dates = [rows[-1]["date"] for rows in (raw.get("legu_monthly") or {}).values() if rows]
                return max(dates) if dates else None
            if key == "csindex":
                dates = [rows[-1]["date"] for rows in (raw.get("csindex") or {}).values() if rows]
                return max(dates) if dates else None
            if key == "bond":
                rows = raw.get("bond") or []
                return rows[-1]["date"] if rows else None
        except Exception:
            return None
        return None

    def _should_fetch_legu(self, now: datetime, old_status: Dict[str, Any], snapshot: Dict[str, Any]) -> bool:
        """乐咕接口较慢且偶发 504，非手动刷新时最多每 30 分钟尝试一次。"""
        if not (snapshot.get("legu_spread") or snapshot.get("legu_monthly")):
            return True
        last_attempt = (old_status.get("legu_spread") or {}).get("last_attempt") or (
            old_status.get("legu_monthly") or {}
        ).get("last_attempt")
        if not last_attempt:
            return True
        try:
            last_dt = datetime.fromisoformat(last_attempt)
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=CST)
            return (now - last_dt).total_seconds() >= 1800
        except Exception:
            return True

    def refresh_official(self, force_legu: bool = True) -> Dict[str, Any]:
        """同步抓取一次官方数据。已有数据源失败时保留旧数据。

        force_legu=False 时，如果 30 分钟内刚尝试过乐咕接口，则本次跳过它，
        只更新中证指数、国债收益率等数据，避免对乐咕造成过多请求。
        """
        if self.offline:
            return {"ok": False, "skipped": True, "message": "离线模式，未抓取"}
        if not self.refresh_lock.acquire(blocking=False):
            return {"ok": False, "busy": True, "message": "已有刷新任务在进行"}
        now = self.now_fn().astimezone(CST)
        now_iso = iso_now(now)
        try:
            with self.lock:
                self.refreshing = True
                self.last_attempt_at = now_iso
                old_raw = self.raw
                old_status = {k: dict(v) for k, v in self.source_status.items()}
                snapshot = {
                    "legu_spread": old_raw.get("legu_spread") or [],
                    "legu_monthly": {k: list(v) for k, v in (old_raw.get("legu_monthly") or {}).items()},
                    "csindex": {k: list(v) for k, v in (old_raw.get("csindex") or {}).items()},
                    "bond": list(old_raw.get("bond") or []),
                }
            include_legu = bool(force_legu or self._should_fetch_legu(now, old_status, snapshot))
            LOG.info("开始刷新官方数据（乐咕=%s）……", "是" if include_legu else "跳过")
            legu_result: Dict[str, Any] = {"updates": {}, "errors": {}}
            csi_result: Dict[str, Any] = {"updates": {}, "errors": {}}
            bond_result: Optional[List[Dict[str, Any]]] = None
            bond_error: Optional[str] = None

            def run_legu() -> Dict[str, Any]:
                return fetch_legulegu()

            def run_csi() -> Dict[str, Any]:
                return fetch_csindex_updates(snapshot)

            def run_bond() -> List[Dict[str, Any]]:
                return fetch_bond_history(snapshot["bond"])

            with ThreadPoolExecutor(max_workers=3) as pool:
                fl = pool.submit(run_legu) if include_legu else None
                fc = pool.submit(run_csi)
                fb = pool.submit(run_bond)
                if fl is not None:
                    try:
                        legu_result = fl.result()
                    except Exception as exc:  # noqa: BLE001
                        legu_result = {"updates": {}, "errors": {"legu_spread": str(exc), "legu_monthly": str(exc)}}
                try:
                    csi_result = fc.result()
                except Exception as exc:  # noqa: BLE001
                    csi_result = {"updates": {}, "errors": {m["id"]: str(exc) for m in INDEX_META}}
                try:
                    bond_result = fb.result()
                except Exception as exc:  # noqa: BLE001
                    bond_error = str(exc)

            legu_updates = legu_result.get("updates") or {}
            legu_errors = legu_result.get("errors") or {}
            csi_updates = csi_result.get("updates") or {}
            csi_errors = csi_result.get("errors") or {}

            new_raw: Dict[str, Any] = {
                "legu_spread": snapshot["legu_spread"],
                "legu_monthly": snapshot["legu_monthly"],
                "csindex": snapshot["csindex"],
                "bond": snapshot["bond"],
            }
            if legu_updates.get("legu_spread"):
                new_raw["legu_spread"] = legu_updates["legu_spread"]
            if legu_updates.get("legu_monthly"):
                monthly = dict(snapshot["legu_monthly"])
                monthly.update(legu_updates["legu_monthly"])
                new_raw["legu_monthly"] = monthly
            if csi_updates:
                csi = dict(snapshot["csindex"])
                csi.update(csi_updates)
                new_raw["csindex"] = csi
            if bond_result:
                new_raw["bond"] = bond_result

            # 源状态
            new_status = {k: dict(v) for k, v in old_status.items()}
            if include_legu:
                if legu_errors.get("legu_spread"):
                    new_status["legu_spread"] = _merge_status(
                        old_status, "legu_spread", status="error",
                        data_date=self._data_date("legu_spread", new_raw),
                        now_iso=now_iso, message=legu_errors["legu_spread"],
                    )
                elif legu_updates.get("legu_spread"):
                    new_status["legu_spread"] = _merge_status(
                        old_status, "legu_spread", status="ok",
                        data_date=self._data_date("legu_spread", new_raw), now_iso=now_iso,
                    )
                else:
                    new_status["legu_spread"] = _merge_status(
                        old_status, "legu_spread", status="error",
                        data_date=self._data_date("legu_spread", new_raw), now_iso=now_iso,
                        message="本次未获取到数据",
                    )

                monthly_ok = bool(legu_updates.get("legu_monthly"))
                if legu_errors.get("legu_monthly"):
                    new_status["legu_monthly"] = _merge_status(
                        old_status, "legu_monthly", status="partial" if monthly_ok else "error",
                        data_date=self._data_date("legu_monthly", new_raw), now_iso=now_iso,
                        message=legu_errors["legu_monthly"],
                    )
                elif monthly_ok:
                    new_status["legu_monthly"] = _merge_status(
                        old_status, "legu_monthly", status="ok",
                        data_date=self._data_date("legu_monthly", new_raw), now_iso=now_iso,
                    )
                else:
                    new_status["legu_monthly"] = _merge_status(
                        old_status, "legu_monthly", status="error",
                        data_date=self._data_date("legu_monthly", new_raw), now_iso=now_iso,
                        message="本次未获取到数据",
                    )

            csi_ok = bool(csi_updates)
            if csi_errors:
                new_status["csindex"] = _merge_status(
                    old_status, "csindex", status="partial" if csi_ok else "error",
                    data_date=self._data_date("csindex", new_raw), now_iso=now_iso,
                    message="；".join(f"{k}：{v}" for k, v in csi_errors.items()),
                )
            elif csi_ok:
                new_status["csindex"] = _merge_status(
                    old_status, "csindex", status="ok",
                    data_date=self._data_date("csindex", new_raw), now_iso=now_iso,
                )
            else:
                new_status["csindex"] = _merge_status(
                    old_status, "csindex", status="error",
                    data_date=self._data_date("csindex", new_raw), now_iso=now_iso,
                    message="本次未获取到数据",
                )

            if bond_error:
                new_status["bond"] = _merge_status(
                    old_status, "bond", status="error",
                    data_date=self._data_date("bond", new_raw), now_iso=now_iso, message=bond_error,
                )
            else:
                new_status["bond"] = _merge_status(
                    old_status, "bond", status="ok",
                    data_date=self._data_date("bond", new_raw), now_iso=now_iso,
                )

            any_success = bool(
                legu_updates or csi_updates or bond_result
            )
            official = build_official(new_raw)
            with self.lock:
                # 实时行情可能在本轮刷新期间并发更新，不能用旧快照覆盖它的状态。
                current_quotes_status = dict(self.source_status.get("quotes") or old_status.get("quotes") or {})
                new_status["quotes"] = current_quotes_status
                self.raw = new_raw
                self.official = official
                self.source_status = new_status
                if any_success:
                    self.official_fetched_at = now_iso
                    self.last_refresh_ok = True
                    self.saved_at = now_iso
                else:
                    self.last_refresh_ok = False
                self.last_refresh_error = None
                self.refreshing = False
            if any_success:
                self._save_cache()
            LOG.info(
                "刷新完成：%s | %s",
                "成功" if any_success else "全部失败",
                " | ".join(
                    f"{item['name']} {item['latest']['date'] if item.get('latest') else '-'}"
                    for item in official["indices"]
                ),
            )
            return {
                "ok": any_success,
                "at": now_iso,
                "errors": {**legu_errors, **csi_errors, **({"bond": bond_error} if bond_error else {})},
            }
        except Exception as exc:  # noqa: BLE001
            LOG.exception("刷新官方数据异常")
            with self.lock:
                self.refreshing = False
                self.last_refresh_ok = False
                self.last_refresh_error = str(exc)
            return {"ok": False, "at": now_iso, "errors": {"all": str(exc)}}
        finally:
            self.refresh_lock.release()

    def refresh_quotes(self) -> Dict[str, Any]:
        """抓取实时行情；失败时保留上一次行情。"""
        if self.offline:
            return {"ok": False, "skipped": True}
        now_iso = iso_now(self.now_fn())
        try:
            quotes = fetch_quotes()
        except Exception as exc:  # noqa: BLE001
            LOG.warning("实时行情抓取失败：%s", exc)
            with self.lock:
                old = dict(self.source_status.get("quotes") or {})
                old.update(
                    {
                        "status": "error",
                        "last_attempt": now_iso,
                        "message": str(exc),
                        "data_date": old.get("data_date"),
                        "last_success": old.get("last_success"),
                    }
                )
                self.source_status["quotes"] = old
            return {"ok": False, "error": str(exc)}
        quote_dates = [q.get("date") for q in quotes.values() if q.get("date")]
        with self.lock:
            self.quotes = quotes
            old = dict(self.source_status.get("quotes") or {})
            old.update(
                {
                    "status": "ok",
                    "data_date": max(quote_dates) if quote_dates else None,
                    "last_success": now_iso,
                    "last_attempt": now_iso,
                    "message": "",
                }
            )
            self.source_status["quotes"] = old
        return {"ok": True, "at": now_iso}

    # ---- 组合快照 ----
    def dashboard(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        at = (now or self.now_fn()).astimezone(CST)
        with self.lock:
            official = self.official
            quotes = dict(self.quotes)
            statuses = {k: dict(v) for k, v in self.source_status.items()}
            refreshing = self.refreshing
            last_attempt = self.last_attempt_at
            fetched_at = self.official_fetched_at
            last_ok = self.last_refresh_ok
            saved_at = self.saved_at
            last_error = self.last_refresh_error

        today = at.date()
        market = market_status(at, quotes)
        warnings: List[str] = list(official.get("warnings") or [])
        indices_payload: List[Dict[str, Any]] = []
        for index in official["indices"]:
            code = index["code"].split(".")[0]
            quote = quotes.get(code)
            intraday = _intraday_estimate(index, quote, at, today)
            indices_payload.append(
                {
                    "id": index["id"],
                    "name": index["name"],
                    "short": index["short"],
                    "code": index["code"],
                    "source": index["source"],
                    "source_short": index["source_short"],
                    "card_source": index.get("card_source", index["source_short"]),
                    "calibrated": index["calibrated"],
                    "anchors": index["anchors"],
                    "notes": index["notes"],
                    "history_start": index["history_start"],
                    "history_end": index["history_end"],
                    "count": index["count"],
                    "series": index["series"],
                    "latest": index["latest"],
                    "quote": quote,
                    "intraday": intraday,
                }
            )

        # 数据源状态与警告
        sources = []
        for definition in SOURCE_DEFS:
            key = definition["key"]
            state = statuses.get(key) or {}
            status_value = state.get("status") or "unknown"
            sources.append(
                {
                    "key": key,
                    "name": definition["name"],
                    "url": definition["url"],
                    "note": definition["note"],
                    "status": status_value,
                    "data_date": state.get("data_date"),
                    "last_success": state.get("last_success"),
                    "last_attempt": state.get("last_attempt"),
                    "message": state.get("message") or "",
                }
            )
            # 中证指数/国债是全部指数的共同底层数据，异常时会影响数据更新，需要明确提示。
            # 乐咕接口只影响官方口径与校准；若缓存仍是最新、或已用中证数据延续，
            # build_official 会生成相应提示，这里不重复告警。数据源状态列表仍会显示其异常。
            if key in ("csindex", "bond") and status_value in ("error", "partial"):
                warnings.append(f"{definition['name']}暂时不可用，当前继续使用缓存数据。")

        # 官方数据日期距今天过久时给出提醒。
        official_dates = [i["latest"]["date"] for i in indices_payload if i.get("latest")]
        if official_dates:
            newest = max(official_dates)
            try:
                if (today - date.fromisoformat(newest)).days > 7:
                    warnings.append(f"官方数据最新日期为 {newest}，已超过一周未更新，请检查网络后刷新。")
            except Exception:
                pass

        unique_warnings = list(dict.fromkeys(warnings))
        return {
            "app": {"name": APP_NAME, "id": APP_ID, "version": VERSION},
            "generated_at": iso_now(at),
            "official_fetched_at": fetched_at,
            "saved_at": saved_at,
            "last_attempt_at": last_attempt,
            "refreshing": refreshing,
            "cached": bool(last_ok is not True and fetched_at),
            "last_refresh_ok": last_ok,
            "last_refresh_error": last_error,
            "market": market,
            "indices": indices_payload,
            "bond": official.get("bond"),
            "sources": sources,
            "warnings": unique_warnings,
            "window_default": DEFAULT_WINDOW,
            "windows": MONTH_WINDOWS,
            "meta": {
                "timezone": "Asia/Shanghai",
                "official_refresh_hint": "交易时段每 10 分钟、其余时段每 30 分钟自动检查；打开程序时会立即检查。",
                "intraday_hint": "交易时段根据实时指数点位与最新官方PE估算，正式值以官方日线为准。",
            },
        }


# ---------------------------------------------------------------------------
# 简单自检（python datasource.py）
# ---------------------------------------------------------------------------


def _selftest() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    manager = DataManager(
        Path(__file__).resolve().parent / "data" / "cache.json",
        Path(__file__).resolve().parent / "data" / "cache.json",
    )
    dash = manager.dashboard()
    for item in dash["indices"]:
        latest = item["latest"]
        if latest:
            print(
                f"{item['name']}: {latest['date']} 利差 {latest['spread']:.2f}% "
                f"PE {latest['pe']} 指数 {latest['close']} 来源 {item['source']}"
            )
        else:
            print(f"{item['name']}: 无数据")
    print("国债：", dash["bond"])
    print("市场：", dash["market"]["label"], "盘中估算：", [i["intraday"] for i in dash["indices"]])
    print("警告：", dash["warnings"])


if __name__ == "__main__":
    _selftest()
