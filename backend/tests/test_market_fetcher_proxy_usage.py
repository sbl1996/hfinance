import os
from pathlib import Path

from app.services import market_fetcher
from app.services.network_proxy_state import VPN_PROXY_URL


FIXTURES_DIR = Path(__file__).parent / "fixtures"


def test_agent_browser_cli_passes_proxy_env_when_enabled(monkeypatch):
    captured: dict = {}

    class DummyResult:
        returncode = 0
        stdout = "ok"
        stderr = ""

    def fake_run(cmd, capture_output, env, text, timeout):
        captured["cmd"] = cmd
        captured["env"] = env
        captured["timeout"] = timeout
        return DummyResult()

    monkeypatch.setattr(market_fetcher.subprocess, "run", fake_run)

    stdout = market_fetcher._agent_browser_cli("open", "https://example.com", source="YAHOO")

    assert stdout == "ok"
    assert captured["env"]["HTTP_PROXY"] == VPN_PROXY_URL
    assert captured["env"]["HTTPS_PROXY"] == VPN_PROXY_URL
    assert captured["env"]["AGENT_BROWSER_IDLE_TIMEOUT_MS"] == market_fetcher.AGENT_BROWSER_IDLE_TIMEOUT_MS
    assert "--session" in captured["cmd"]
    assert "--profile" in captured["cmd"]
    session_idx = captured["cmd"].index("--session")
    assert captured["cmd"][session_idx + 1] == "hfinance-yahoo-vpn"


def test_agent_browser_cli_retries_failed_connection(monkeypatch):
    calls = 0
    sleeps: list[int] = []

    class FailedResult:
        returncode = 1
        stdout = ""
        stderr = "Could not configure browser: Failed to connect: No such file or directory"

    class SuccessResult:
        returncode = 0
        stdout = "ok"
        stderr = ""

    def fake_run(*args, **kwargs):
        nonlocal calls
        calls += 1
        return FailedResult() if calls < 3 else SuccessResult()

    monkeypatch.setattr(market_fetcher.subprocess, "run", fake_run)
    monkeypatch.setattr(market_fetcher.time, "sleep", sleeps.append)

    assert market_fetcher._agent_browser_cli("open", "https://example.com", source="YAHOO") == "ok"
    assert calls == 3
    assert sleeps == [market_fetcher.AGENT_BROWSER_CONNECT_RETRY_SECONDS] * 2


def test_fetch_cn_index_eastmoney_parses_after_hours_layout(monkeypatch):
    snapshot = '''
        - generic
          - StaticText "红利低波"
          - StaticText "H30269"
          - emphasis
          - StaticText "10607.56"
          - StaticText "-102.21-0.95%"
    '''

    monkeypatch.setattr(market_fetcher.time, "sleep", lambda _: None)
    monkeypatch.setattr(
        market_fetcher,
        "_agent_browser_cli",
        lambda command, *args, **kwargs: snapshot if command == "snapshot" else "",
    )

    result = market_fetcher._fetch_cn_index_eastmoney("H30269")

    assert result is not None
    assert result["price"] == 10607.56


def test_fetch_cn_index_yahoo_parses_quote_snapshot(monkeypatch):
    snapshot = (FIXTURES_DIR / "H30269.yahoo.snapshot").read_text()

    monkeypatch.setattr(market_fetcher.time, "sleep", lambda _: None)
    monkeypatch.setattr(
        market_fetcher,
        "_agent_browser_cli",
        lambda command, *args, **kwargs: snapshot if command == "snapshot" else "",
    )

    result = market_fetcher._fetch_cn_index_yahoo("H30269")

    assert result is not None
    assert result["price"] == 10975.8
    assert result["currency"] == "CNY"
    assert result["growth_rate"] == 0.0108


def test_fetch_cn_index_yahoo_retries_empty_snapshot(monkeypatch):
    snapshot = (FIXTURES_DIR / "H30269.yahoo.snapshot").read_text()
    snapshots = iter(["(empty page)", "(empty page)", snapshot])

    monkeypatch.setattr(market_fetcher.time, "sleep", lambda _: None)
    monkeypatch.setattr(
        market_fetcher,
        "_agent_browser_cli",
        lambda command, *args, **kwargs: next(snapshots) if command == "snapshot" else "",
    )

    result = market_fetcher._fetch_cn_index_yahoo("H30269")

    assert result is not None
    assert result["price"] == 10975.8


def test_fetch_cn_index_yahoo_uses_proxy_route_for_snapshot(monkeypatch):
    snapshot = (FIXTURES_DIR / "H30269.yahoo.snapshot").read_text()
    calls: list[tuple[str, str | None]] = []

    def fake_agent_browser(command, *args, source=None):
        calls.append((command, source))
        return snapshot if command == "snapshot" else ("H30269.SS" if command == "wait" else "")

    monkeypatch.setattr(market_fetcher.time, "sleep", lambda _: None)
    monkeypatch.setattr(market_fetcher, "_agent_browser_cli", fake_agent_browser)

    result = market_fetcher._fetch_cn_index_yahoo("H30269")

    assert result is not None
    assert calls[:3] == [("open", "YAHOO"), ("wait", "YAHOO"), ("snapshot", "YAHOO")]


def test_fetch_us_stock_wraps_akshare_call_with_proxy_env(monkeypatch):
    captured: dict = {}

    class DummyDataFrame:
        empty = False

        def __len__(self):
            return 2

        @property
        def iloc(self):
            rows = [
                {"close": 99.5, "date": "2026-06-22"},
                {"close": 101.0, "date": "2026-06-23"},
            ]

            class _ILoc:
                def __getitem__(self, index):
                    return rows[index]

            return _ILoc()

    def fake_index_us_stock_sina(symbol):
        captured["symbol"] = symbol
        captured["HTTP_PROXY"] = os.environ.get("HTTP_PROXY")
        captured["HTTPS_PROXY"] = os.environ.get("HTTPS_PROXY")
        return DummyDataFrame()

    monkeypatch.setattr(market_fetcher.ak, "index_us_stock_sina", fake_index_us_stock_sina)

    result = market_fetcher.fetch_us_stock("tsla")

    assert result is not None
    assert captured["symbol"] == "TSLA"
    assert captured["HTTP_PROXY"] is None
    assert captured["HTTPS_PROXY"] is None


def test_fetch_hk_stock_tencent_http_parses_quote_and_uses_route(monkeypatch):
    captured: dict = {}
    payload = (
        'v_hk09660="100~地平线机器人-W~09660~3.415~3.455~3.420~92593969.0~0~0~3.415~'
        '0~0~0~0~0~0~0~0~0~3.415~0~0~0~0~0~0~0~0~0~92593969.0~2026/12/15 16:08:50~'
        '-0.040~-1.16~3.485~3.355";'
    ).encode("gbk")

    class DummyResponse:
        content = payload

        def raise_for_status(self):
            return None

    def fake_get(url, timeout):
        captured["url"] = url
        captured["timeout"] = timeout
        captured["HTTP_PROXY"] = os.environ.get("HTTP_PROXY")
        captured["HTTPS_PROXY"] = os.environ.get("HTTPS_PROXY")
        return DummyResponse()

    monkeypatch.setattr(market_fetcher.httpx, "get", fake_get)

    result = market_fetcher._fetch_hk_stock_tencent_http("9660")

    assert result == {
        "price": 3.415,
        "price_date": "2026-12-15",
        "currency": "HKD",
        "growth_rate": -0.0116,
    }
    assert captured["url"] == "https://qt.gtimg.cn/q=hk09660"
    assert captured["HTTP_PROXY"] is None
    assert captured["HTTPS_PROXY"] is None


def test_fetch_hk_stock_prefers_tencent_http_before_browser(monkeypatch):
    expected = {"price": 3.415, "price_date": "2026-12-15", "currency": "HKD", "growth_rate": -0.0116}
    monkeypatch.setattr(market_fetcher, "_fetch_hk_stock_tencent_http", lambda code: expected)
    monkeypatch.setattr(
        market_fetcher,
        "_fetch_hk_stock_tencent",
        lambda code: (_ for _ in ()).throw(AssertionError("should not fall back to browser")),
    )

    assert market_fetcher.fetch_hk_stock("09660") == expected
