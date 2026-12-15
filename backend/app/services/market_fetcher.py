"""
行情抓取模块 - 获取各市场行情数据

支持的行情类型：
- 港股：agent-browser 富途网页爬取（fallback: stock_hk_hist_min_em）
- A股/ETF：fund_etf_spot_em / stock_zh_a_spot_em
- 场外基金：fund_open_fund_info_em
- 美股：index_us_stock_sina（日线最新 close）
- 国内指数：东方财富网页
- 汇率：fx_spot_quote
"""

import logging
import os
import platform
import re
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

import akshare as ak
import httpx
import pandas as pd

from app.core.config import get_settings
from app.repositories import price_repo
from app.services.network_proxy_state import build_route_env, get_route_policies, outbound_route_env

logger = logging.getLogger(__name__)
settings = get_settings()

FUND_DAILY_CACHE_TTL_SECONDS = 3600
_fund_daily_cache_df: pd.DataFrame | None = None
_fund_daily_cache_expires_at: float = 0.0
AGENT_BROWSER_CONNECT_RETRIES = 2
AGENT_BROWSER_CONNECT_RETRY_SECONDS = 2
AGENT_BROWSER_IDLE_TIMEOUT_MS = "300000"
AGENT_BROWSER_PROFILE_ROOT = Path(settings.DB_PATH).resolve().parent / "agent_browser_profiles"
YAHOO_SNAPSHOT_RETRIES = 6
YAHOO_SNAPSHOT_RETRY_SECONDS = 2


def _fetch_hk_stock_akshare(code: str) -> dict | None:
    """
    通过 AKShare 获取港股价格
    :param code: 港股代码，如 "00700"
    :return: {"price": float, "price_date": str, "currency": "HKD", "growth_rate": float} 或 None
    """
    try:
        start_date = datetime.now() - timedelta(days=3)
        with outbound_route_env("AK_HK"):
            df = ak.stock_hk_hist_min_em(symbol=code, start_date=start_date.strftime("%Y-%m-%d %H:%M:%S"))
        if df.empty:
            logger.warning(f"港股 {code} 未找到行情数据")
            return None
        row = df.iloc[-1]
        latest_price = float(row["收盘"])
        price_date = str(row["时间"])[:10]
        # 计算日增长率：用最后一条和倒数第二条的收盘价
        if len(df) >= 2:
            prev_close = float(df.iloc[-2]["收盘"])
            growth_rate = (latest_price - prev_close) / prev_close if prev_close != 0 else 0.0
        else:
            growth_rate = 0.0
        return {
            "price": latest_price,
            "price_date": price_date,
            "currency": "HKD",
            "growth_rate": growth_rate,
        }
    except Exception as e:
        logger.error(f"AKShare 获取港股 {code} 行情失败: {e}")
        return None


def _agent_browser_session_name(source: str) -> str:
    route = get_route_policies().get(source, "DIRECT")
    return f"hfinance-{source.lower()}-{route.lower()}"


def _agent_browser_cli(*args: str, source: str = "DIRECT") -> str:
    """调用全局 agent-browser CLI，按数据源与路由隔离常驻会话与缓存目录。"""
    session_name = _agent_browser_session_name(source)
    profile_dir = AGENT_BROWSER_PROFILE_ROOT / session_name
    os.makedirs(profile_dir, exist_ok=True)

    cmd = [
        "agent-browser",
        "--session",
        session_name,
        "--profile",
        str(profile_dir),
    ]
    if platform.system() == "Linux":
        cmd.extend(["--args", "--no-sandbox"])
    cmd.extend(args)

    env = build_route_env(source)
    env.setdefault("AGENT_BROWSER_IDLE_TIMEOUT_MS", AGENT_BROWSER_IDLE_TIMEOUT_MS)

    for attempt in range(AGENT_BROWSER_CONNECT_RETRIES + 1):
        result = subprocess.run(
            cmd,
            capture_output=True,
            env=env,
            text=True,
            timeout=settings.MARKET_FETCH_TIMEOUT,
        )
        if result.returncode == 0:
            return result.stdout.strip()

        error = result.stderr.strip()
        if "Failed to connect:" not in error or attempt == AGENT_BROWSER_CONNECT_RETRIES:
            raise RuntimeError(f"agent-browser 命令失败: {error}")

        logger.warning(
            "agent-browser 连接失败，%s 秒后重试（%s/%s）: %s",
            AGENT_BROWSER_CONNECT_RETRY_SECONDS,
            attempt + 1,
            AGENT_BROWSER_CONNECT_RETRIES,
            error,
        )
        time.sleep(AGENT_BROWSER_CONNECT_RETRY_SECONDS)

    raise AssertionError("unreachable")


def _fetch_hk_stock_tencent_http(code: str) -> dict | None:
    """
    通过腾讯财经 HTTP 行情接口 (qt.gtimg.cn) 获取港股实时价格。
    :param code: 港股代码，如 "00700"
    :return: {"price": float, "price_date": str, "currency": "HKD", "growth_rate": float} 或 None
    """
    symbol = f"hk{code.zfill(5)}"
    url = f"https://qt.gtimg.cn/q={symbol}"
    try:
        with outbound_route_env("TENCENT"):
            resp = httpx.get(url, timeout=min(settings.MARKET_FETCH_TIMEOUT, 10))
            resp.raise_for_status()
        text = resp.content.decode("gbk", errors="replace")
        match = re.search(rf'v_{re.escape(symbol)}="([^"]+)"', text)
        if not match:
            logger.warning("腾讯 HTTP 接口未返回港股 %s 数据: %s", code, text[:120])
            return None

        parts = match.group(1).split("~")
        if len(parts) <= 32:
            logger.warning("腾讯 HTTP 接口港股 %s 字段不足: %s", code, len(parts))
            return None

        latest_price = float(parts[3])
        if latest_price <= 0:
            logger.warning("腾讯 HTTP 接口港股 %s 价格无效: %s", code, parts[3])
            return None

        growth_rate = float(parts[32]) / 100 if parts[32] else 0.0
        raw_dt = parts[30].strip()
        date_match = re.match(r"(\d{4})/(\d{2})/(\d{2})", raw_dt)
        price_date = (
            f"{date_match.group(1)}-{date_match.group(2)}-{date_match.group(3)}"
            if date_match
            else datetime.now().strftime("%Y-%m-%d")
        )
        return {
            "price": latest_price,
            "price_date": price_date,
            "currency": "HKD",
            "growth_rate": growth_rate,
        }
    except Exception as e:
        logger.error("腾讯 HTTP 接口获取港股 %s 行情失败: %s", code, e)
        return None


def _fetch_hk_stock_tencent(code: str) -> dict | None:
    """
    通过 agent-browser 访问腾讯网港股页面，直接从 stdout 的 title 中快速解析价格和涨幅
    :param code: 港股代码，如 "00700"
    :return: {"price": float, "price_date": str, "currency": "HKD", "growth_rate": float} 或 None
    """
    try:
        # 腾讯网港股页面 URL，港股代码补足5位
        url = f"https://gu.qq.com/hk{code.zfill(5)}/gp"
        stdout = _agent_browser_cli("open", url, source="TENCENT")

        # 解析 stdout 中的 title 信息，第一行格式例如：
        # ✓ 腾讯控股 428.200 3.200(+0.75%)_财经频道_腾讯网
        # ✓ 地平线机器人-W 5.280 -0.410(-7.21%)_财经频道_腾讯网
        lines = stdout.splitlines()
        if not lines:
            logger.warning(f"腾讯网抓取港股 {code} 返回内容为空")
            return None

        title_line = lines[0].strip()
        # 匹配价格与括号内的涨跌幅百分比
        pattern = r"(\d+(?:\.\d+)?)\s+[+-]?\d+(?:\.\d+)?\(([-+]?\d+(?:\.\d+)?)%\)_财经频道_腾讯网"
        match = re.search(pattern, title_line)
        if not match:
            logger.warning(f"腾讯网抓取无法从标题解析港股 {code} 的价格与日增长率。标题: {title_line}")
            return None

        latest_price = float(match.group(1))
        growth_rate = float(match.group(2)) / 100  # 转为小数，例如 -7.21 -> -0.0721

        return {
            "price": latest_price,
            "price_date": datetime.now().strftime("%Y-%m-%d"),
            "currency": "HKD",
            "growth_rate": growth_rate,
        }
    except FileNotFoundError:
        logger.warning("agent-browser 命令未找到，腾讯网浏览器抓取不可用")
        return None
    except subprocess.TimeoutExpired:
        logger.error(f"agent-browser 腾讯网获取港股 {code} 行情超时")
        return None
    except Exception as e:
        logger.error(f"腾讯网获取港股 {code} 行情失败: {e}")
        return None


def _fetch_hk_stock_futu(code: str) -> dict | None:
    """
    通过 agent-browser 访问富途港股页面获取价格（作为第二优先级备份）
    :param code: 港股代码，如 "00700"
    :return: {"price": float, "price_date": str, "currency": "HKD", "growth_rate": float} 或 None
    """
    try:
        # 1. 打开富途港股行情页
        url = f"https://www.futunn.com/stock/{code}-HK"
        _agent_browser_cli("open", url, source="FUTU")

        # 2. 等待页面加载
        time.sleep(3)

        # 3. 获取页面快照文本
        snap_text = _agent_browser_cli("snapshot", source="FUTU")

        # 4. 用富途页面结构提取最新价和涨幅
        pattern = (
            r'- StaticText "添加自选"\s+'
            r'- list\s+'
            r'- listitem \[level=1\]\s+'
            r'- StaticText "(\d+(?:\.\d+)?)"\s+'
            r'- listitem \[level=1\]\s+\s+'
            r'- StaticText "[+-]?\d+(?:\.\d+)?(?:[+-]|\s*\()?(\d+(?:\.\d+)?)\)?%'
        )
        match = re.search(pattern, snap_text, re.DOTALL)
        if not match:
            logger.warning(f"富途抓取未在页面快照中找到港股 {code} 的价格与日增长率")
            return None

        latest_price = float(match.group(1))
        growth_rate = float(match.group(2)) / 100  # 页面显示百分比，转为小数，例如7.03 -> 0.0703
        return {
            "price": latest_price,
            "price_date": datetime.now().strftime("%Y-%m-%d"),
            "currency": "HKD",
            "growth_rate": growth_rate,
        }
    except FileNotFoundError:
        logger.warning("agent-browser 命令未找到，富途浏览器抓取不可用")
        return None
    except subprocess.TimeoutExpired:
        logger.error(f"agent-browser 富途获取港股 {code} 行情超时")
        return None
    except Exception as e:
        logger.error(f"富途浏览器获取港股 {code} 行情失败: {e}")
        return None


def fetch_hk_stock(code: str) -> dict | None:
    """
    获取港股价格
    降级顺序：腾讯 HTTP (qt.gtimg.cn) -> 腾讯网 (Tencent) -> 富途网页 (Futu) -> AKShare
    :param code: 港股代码，如 "00700"
    :return: {"price": float, "price_date": str, "currency": "HKD", "growth_rate": float} 或 None
    """
    # 1. 优先尝试腾讯 HTTP 行情接口
    result = _fetch_hk_stock_tencent_http(code)
    if result is not None:
        return result
    logger.info(f"港股 {code} 腾讯 HTTP 接口抓取失败，尝试腾讯网网页抓取")

    # 2. 降级尝试腾讯网快速抓取
    result = _fetch_hk_stock_tencent(code)
    if result is not None:
        return result
    logger.info(f"港股 {code} 腾讯网抓取失败，尝试富途网页抓取")

    # 2. 降级尝试富途抓取
    result = _fetch_hk_stock_futu(code)
    if result is not None:
        return result
    logger.info(f"港股 {code} 富途网页抓取失败，尝试 AKShare fallback")

    # 3. 降级尝试 AKShare
    return _fetch_hk_stock_akshare(code)


def fetch_a_etf(code: str) -> dict | None:
    """
    获取 A 股/ETF 价格
    :param code: 证券代码，如 "510300"
    :return: {"price": float, "price_date": str, "currency": "CNY", "growth_rate": float} 或 None
    """
    try:
        # 先尝试 ETF
        if code.startswith(("51", "15", "16", "50", "52", "56", "58")):
            with outbound_route_env("AK_A"):
                df = ak.fund_etf_spot_em()
            row = df[df["代码"] == code]
            if not row.empty:
                latest_price = float(row.iloc[0]["最新价"])
                growth_rate = float(row.iloc[0].get("涨跌幅", 0)) / 100 if "涨跌幅" in df.columns else 0.0
                return {
                    "price": latest_price,
                    "price_date": datetime.now().strftime("%Y-%m-%d"),
                    "currency": "CNY",
                    "growth_rate": growth_rate,
                }
        # 再尝试 A 股
        with outbound_route_env("AK_A"):
            df = ak.stock_zh_a_spot_em()
        row = df[df["代码"] == code]
        if not row.empty:
            latest_price = float(row.iloc[0]["最新价"])
            growth_rate = float(row.iloc[0].get("涨跌幅", 0)) / 100 if "涨跌幅" in df.columns else 0.0
            return {
                "price": latest_price,
                "price_date": datetime.now().strftime("%Y-%m-%d"),
                "currency": "CNY",
                "growth_rate": growth_rate,
            }
        logger.warning(f"A股/ETF {code} 未找到行情数据")
        return None
    except Exception as e:
        logger.error(f"获取 A股/ETF {code} 行情失败: {e}")
        return None


def fetch_us_stock(code: str) -> dict | None:
    """
    获取美股/美股指数最新收盘价
    :param code: 美股代码，如 "TSLA"、".NDX"
    :return: {"price": float, "price_date": str, "currency": "USD", "growth_rate": float} 或 None
    """
    try:
        symbol = str(code).strip().upper()
        with outbound_route_env("AK_US"):
            df = ak.index_us_stock_sina(symbol=symbol)
        if df.empty:
            logger.warning(f"美股 {symbol} 未找到行情数据")
            return None

        row = df.iloc[-1]
        latest_price = float(row["close"])
        price_date = str(row["date"])[:10]

        growth_rate = 0.0
        if len(df) >= 2:
            prev_close = float(df.iloc[-2]["close"])
            if prev_close != 0:
                growth_rate = (latest_price - prev_close) / prev_close

        return {
            "price": latest_price,
            "price_date": price_date,
            "currency": "USD",
            "growth_rate": growth_rate,
        }
    except Exception as e:
        logger.error(f"获取美股 {code} 行情失败: {e}")
        return None


def fetch_cn_index(code: str) -> dict | None:
    """
    获取国内指数最新点位。
    :param code: 指数代码，如 "H30269"
    :return: {"price": float, "price_date": str, "currency": "CNY", "growth_rate": float} 或 None
    """
    symbol = str(code).strip().upper()
    result = _fetch_cn_index_yahoo(symbol)
    if result is not None:
        return result

    logger.info(f"Yahoo Finance 获取指数 {symbol} 行情失败，尝试雪球 fallback")
    result = _fetch_cn_index_xueqiu(symbol)
    if result is not None:
        return result

    logger.info(f"雪球获取指数 {symbol} 行情失败，尝试东方财富 fallback")
    return _fetch_cn_index_eastmoney(symbol)


def _fetch_cn_index_xueqiu(symbol: str) -> dict | None:
    """通过雪球指数页抓取最新点位和涨跌幅。"""
    xueqiu_symbol = symbol if symbol.startswith("CSI") else f"CSI{symbol}"
    try:
        url = f"https://xueqiu.com/S/{xueqiu_symbol}/notices"
        _agent_browser_cli("open", url, source="XUEQIU")

        match = None
        for _ in range(3):
            time.sleep(2)
            snap_text = _agent_browser_cli("snapshot", source="XUEQIU")
            match = re.search(
                r'link "加自选".*?strong\s+- StaticText "(\d+(?:\.\d+)?)"\s+'
                r'- StaticText "[+-]?\d+(?:\.\d+)?\s+([+-]?\d+(?:\.\d+)?)%"',
                snap_text,
                re.DOTALL,
            )
            if match:
                break

        if not match:
            logger.warning(f"雪球指数页未找到 {xueqiu_symbol} 最新点位")
            return None

        return {
            "price": float(match.group(1)),
            "price_date": datetime.now().strftime("%Y-%m-%d"),
            "currency": "CNY",
            "growth_rate": float(match.group(2)) / 100,
        }
    except FileNotFoundError:
        logger.warning("agent-browser 命令未找到，雪球指数抓取不可用")
        return None
    except subprocess.TimeoutExpired:
        logger.error(f"agent-browser 雪球获取指数 {xueqiu_symbol} 行情超时")
        return None
    except Exception as e:
        logger.error(f"雪球获取指数 {xueqiu_symbol} 行情失败: {e}")
        return None


def _fetch_cn_index_eastmoney(symbol: str) -> dict | None:
    """通过东方财富指数页兜底抓取最新点位。"""
    eastmoney_symbol = symbol[3:] if symbol.startswith("CSI") else symbol
    try:
        url = f"https://quote.eastmoney.com/zz/2.{eastmoney_symbol}.html"
        _agent_browser_cli("open", url, source="EASTMONEY")

        match = None
        for _ in range(3):
            time.sleep(2)
            snap_text = _agent_browser_cli("snapshot", source="EASTMONEY")
            # 盘中页面通常带“最新：”，收盘后则会显示为代码后紧跟价格。
            match = re.search(r"最新[:：]\s*(\d+(?:\.\d+)?)", snap_text)
            if not match:
                match = re.search(
                    rf'StaticText "{re.escape(eastmoney_symbol)}".*?'
                    r'StaticText "(\d+(?:\.\d+)?)"',
                    snap_text,
                    re.DOTALL,
                )
            if match:
                break

        if not match:
            logger.warning(f"东方财富指数页未找到 {eastmoney_symbol} 最新点位")
            return None

        return {
            "price": float(match.group(1)),
            "price_date": datetime.now().strftime("%Y-%m-%d"),
            "currency": "CNY",
            "growth_rate": 0.0,
        }
    except FileNotFoundError:
        logger.warning("agent-browser 命令未找到，东方财富指数抓取不可用")
        return None
    except subprocess.TimeoutExpired:
        logger.error(f"agent-browser 东方财富获取指数 {eastmoney_symbol} 行情超时")
        return None
    except Exception as e:
        logger.error(f"东方财富获取指数 {eastmoney_symbol} 行情失败: {e}")
        return None


def _parse_cn_index_yahoo_snapshot(snapshot: str, yahoo_symbol: str) -> dict | None:
    """从 Yahoo 指数页 snapshot 中提取报价。"""
    match = re.search(
        rf'heading "[^"]*\({re.escape(yahoo_symbol)}\)"[^\n]*.*?'
        r'StaticText "([\d,]+(?:\.\d+)?)".*?'
        r'StaticText "([+\-−]?[\d,]+(?:\.\d+)?)".*?'
        r'StaticText "\(([+\-−]?[\d.]+)%\)"',
        snapshot,
        re.DOTALL,
    )
    if not match:
        return None

    return {
        "price": float(match.group(1).replace(",", "")),
        "price_date": datetime.now().strftime("%Y-%m-%d"),
        "currency": "CNY",
        "growth_rate": float(match.group(3).replace("−", "-")) / 100,
    }


def _fetch_cn_index_yahoo(symbol: str) -> dict | None:
    """通过 Yahoo Finance 指数页兜底抓取最新点位和涨跌幅。"""
    yahoo_symbol = symbol if symbol.endswith((".SS", ".SZ")) else f"{symbol}.SS"
    try:
        url = f"https://finance.yahoo.com/quote/{yahoo_symbol}/"
        _agent_browser_cli("open", url, source="YAHOO")
        # open 只完成导航，报价由页面脚本异步填充；等待标题出现再读取 snapshot。
        _agent_browser_cli("wait", "--text", yahoo_symbol, source="YAHOO")

        result = None
        for _ in range(YAHOO_SNAPSHOT_RETRIES):
            time.sleep(YAHOO_SNAPSHOT_RETRY_SECONDS)
            snap_text = _agent_browser_cli("snapshot", source="YAHOO")
            result = _parse_cn_index_yahoo_snapshot(snap_text, yahoo_symbol)
            if result is not None:
                break

        if result is None:
            logger.warning(f"Yahoo Finance 页面未找到 {yahoo_symbol} 最新点位")
            return None
        return result
    except FileNotFoundError:
        logger.warning("agent-browser 命令未找到，Yahoo Finance 抓取不可用")
        return None
    except subprocess.TimeoutExpired:
        logger.error(f"agent-browser Yahoo Finance 获取指数 {yahoo_symbol} 超时")
        return None
    except Exception as e:
        logger.error(f"Yahoo Finance 获取指数 {yahoo_symbol} 失败: {e}")
        return None


async def fetch_fund_nav(code: str, currency: str = "CNY", force_refresh: bool = False) -> dict | None:
    """
    获取场外基金净值
    :param code: 基金代码，如 "000001"
    :return: {"price": float, "price_date": str, "currency": currency, "growth_rate": float} 或 None
    """
    try:
        df = _get_fund_open_fund_daily_df(force_refresh=force_refresh)
        if df.empty:
            logger.warning(f"基金 {code} 未找到净值数据")
            return None

        fund_row = df[df["基金代码"].astype(str).str.zfill(6) == str(code).zfill(6)]
        if fund_row.empty:
            logger.warning(f"基金 {code} 未在日净值总表中找到")
            return None

        row = fund_row.iloc[0]
        nav_columns: list[tuple[str, str]] = []
        for column in df.columns:
            match = re.fullmatch(r"(\d{4}-\d{2}-\d{2})-单位净值", str(column))
            if match:
                nav_columns.append((match.group(1), column))

        nav_columns.sort(key=lambda item: item[0], reverse=True)

        nav = None
        nav_date = None
        previous_nav = None
        for date_str, column in nav_columns:
            value = row.get(column)
            if pd.isna(value) or value == "":
                continue

            try:
                numeric_value = float(value)
            except (ValueError, TypeError):
                continue

            if nav is None:
                nav = numeric_value
                nav_date = date_str
            else:
                previous_nav = numeric_value
                break

        if nav is None or nav_date is None:
            logger.warning(f"基金 {code} 未找到有效单位净值")
            return None

        if previous_nav is None:
            previous_price = await price_repo.get_previous_price(str(code).zfill(6), nav_date)
            if previous_price is not None:
                try:
                    previous_nav = float(previous_price["price"])
                except (ValueError, TypeError, KeyError):
                    previous_nav = None

        growth_rate = 0.0
        if previous_nav is not None and previous_nav != 0:
            growth_rate = (nav - previous_nav) / previous_nav

        return {
            "price": nav,
            "price_date": nav_date,
            "currency": currency,
            "growth_rate": growth_rate,
        }
    except Exception as e:
        logger.error(f"获取基金 {code} 净值失败: {e}")
        return None


def _get_fund_open_fund_daily_df(force_refresh: bool = False) -> pd.DataFrame:
    """获取场外基金日净值总表，使用进程内 1 小时缓存降低 AKShare 调用频率。"""
    global _fund_daily_cache_df, _fund_daily_cache_expires_at

    now = time.time()
    if (
        not force_refresh
        and _fund_daily_cache_df is not None
        and now < _fund_daily_cache_expires_at
    ):
        return _fund_daily_cache_df

    logger.info("刷新基金日净值总表缓存")
    with outbound_route_env("AK_FUND"):
        df = ak.fund_open_fund_daily_em()
    _fund_daily_cache_df = df
    _fund_daily_cache_expires_at = now + FUND_DAILY_CACHE_TTL_SECONDS
    return df


def invalidate_fund_nav_cache() -> None:
    """手动清空场外基金日净值总表缓存。"""
    global _fund_daily_cache_df, _fund_daily_cache_expires_at

    _fund_daily_cache_df = None
    _fund_daily_cache_expires_at = 0.0


def fetch_cny_fx_rates() -> dict[str, dict]:
    """
    获取主要外汇兑人民币汇率。
    :return: {"HKDCNY": {"rate": float, "rate_date": str}, "USDCNY": {...}}
    """
    try:
        with outbound_route_env("CHINAMONEY"):
            df = ak.fx_spot_quote()
        rate_date = datetime.now().strftime("%Y-%m-%d")
        pair_mapping = {
            "HKD/CNY": "HKDCNY",
            "USD/CNY": "USDCNY",
        }
        results: dict[str, dict] = {}

        for source_pair, target_pair in pair_mapping.items():
            row = df[df["货币对"] == source_pair]
            if row.empty:
                logger.warning("未找到 %s 汇率数据", source_pair)
                continue

            rate_row = row.iloc[0]
            rate = (rate_row["买报价"] + rate_row["卖报价"]) / 2
            results[target_pair] = {
                "rate": rate,
                "rate_date": rate_date,
            }

        return results
    except Exception as e:
        logger.error(f"获取外汇兑人民币汇率失败: {e}")
        return {}


def fetch_hkdcny_rate() -> dict | None:
    """
    获取 HKD/CNY 汇率
    :return: {"rate": float, "rate_date": str} 或 None
    """
    return fetch_cny_fx_rates().get("HKDCNY")
