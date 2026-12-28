"""TopHap 适配器 v2 测试：实测 9 tools 链路 + OAuth + 降级。

无 refresh 测试：Secure Vault 按平台设计是 opaque 的（存进读不回），静默刷新
此路不通——401/过期一律降级并提示重跑授权脚本。

全部 fixture/模拟：不调用真实公网、不读真实 token、不写真实 .env/vault。
测试铁律：跑前已删 dealdesk.db 隔离。"""
import importlib.util
import json
import os
from pathlib import Path

import pytest

from app import research_pipeline as rp
from app import tophap
from app.services import http_capped

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def env_clean(monkeypatch):
    monkeypatch.setenv("TOPHAP_ENABLED", "0")
    for k in ("TOPHAP_ACCESS_TOKEN", "TOPHAP_TOKEN",
              "TOPHAP_TOKEN_EXPIRES_AT",
              "TOPHAP_TOKEN_ENDPOINT", "TOPHAP_CLIENT_ID"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("TOPHAP_MCP_URL", "https://mcp.tophap.local/api/mcp")
    # 进程级 _ACCESS_STATE 隔离（台账第 97 项）：计费链用例（_enable+enrich）
    # 会把真 dict 写成 ok/limit_reached，若不逐测恢复，同会话后跑的状态类
    # 用例（如 test_golden_v1 的 /api/tophap/status）会读到泄漏值。
    # 快照捕获 dict 对象本体：_fresh_access_state 以 monkeypatch 替换属性时，
    # 本 fixture 的恢复仍写回原对象，monkeypatch 撤销后即原值。
    state_obj = tophap._ACCESS_STATE
    snapshot = dict(state_obj)
    yield
    state_obj.clear()
    state_obj.update(snapshot)


# ---------- fixtures ----------

TOOLS9 = ["find_property_by_address", "search_properties", "get_property_detail",
          "get_property_insights", "get_property_cma", "get_building_units",
          "search_schools", "get_school_detail", "lookup_area_boundary"]

DETAIL = {
    "attomId": 169551792, "propType": "Single Family", "propClass": "Residential",
    "beds": 4, "baths": 2.5, "stories": 2, "sqft": 2800,
    "lotSqft": 6000, "yearBuilt": 1998, "unitCount": 1,
    "neighborhood": {"name": "Tampa Heights"},
    "avmValue": 500000, "avmLow": 450000, "avmHigh": 550000,
    "taxAmount": 9000, "taxYear": 2025,
    "assessedValue": 480000, "assessedYear": 2025, "marketValue": 510000,
    "lastSaleAmount": 440000, "lastSaleDate": "2022-05-01",
    "floodFemaZone": "X", "loanPositions": [{}, {}],
    "pdfReportUrl": "https://www.tophap.com/api/reports/property/169551792",
}
INSIGHTS = {
    "transactions": [{"date": "2022-05-01", "transType": "Resale",
                      "amount": 440000, "pricePerSqft": 157, "docNumber": "12345"}],
    "community": {"name": "ZIP 33602", "medianHouseholdIncome": 75000, "crimeIndex": 120},
    "districtName": "Hillsborough County",
    "schools": [{"name": "PS 101", "level": "Elementary", "rating": "B",
                 "distanceMiles": 0.4}],
    "preforeclosure": [],
}
CMA = {"comparables": [
    {"address": "124 Main St", "city": "Tampa", "salePrice": 495000,
     "saleDate": "2026-06-01", "pricePerSqft": 183,
     "beds": 4, "baths": 2, "sqft": 2700, "yearBuilt": 2000, "distanceMiles": 0.3},
    {"address": "130 Main St", "city": "Tampa", "salePrice": 510000,
     "saleDate": "2026-04-15", "pricePerSqft": 176,
     "beds": 4, "baths": 2.5, "sqft": 2900, "yearBuilt": 1999, "distanceMiles": 0.5},
], "trend": [
    {"year": 2023, "medSalePrice": 420000, "avgSalePrice": 450000, "homeSaleCount": 100},
    {"year": 2024, "medSalePrice": 440000, "avgSalePrice": 470000, "homeSaleCount": 110},
], "trendArea": "ZIP 33602",
    "criteria": {"miles": 3, "saleDateMonths": 18, "maxComps": 6},
    "widened": False,
    "pdfReportUrl": "https://www.tophap.com/api/reports/property/169551792/cma"}
SCHOOLS = {"schools": [{"name": "PS 101", "level": "Elementary", "rating": "B",
                        "distanceMiles": 0.4}]}


class FakeResp:
    def __init__(self, body, status=200, ctype="application/json"):
        self.status_code = status
        self.headers = {"content-type": ctype}
        self._body = body
        self.encoding = "utf-8"

    @property
    def text(self):
        return self._body if isinstance(self._body, str) else json.dumps(self._body)

    def json(self):
        return json.loads(self.text)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_bytes(self, chunk_size=65536):
        data = self.text.encode()
        for i in range(0, len(data), chunk_size):
            yield data[i:i + chunk_size]


def _patch_http(monkeypatch, fake_post):
    """生产 _rpc/_notify 已改 http_capped.post_capped（httpx.stream）：
    把 fake_post 适配成 stream 替身，fake 本体逻辑不变。"""
    def fake_stream(method, url, **kwargs):
        return fake_post(url, json=kwargs.get("json"),
                         headers=kwargs.get("headers"),
                         timeout=kwargs.get("timeout"),
                         data=kwargs.get("data"))
    monkeypatch.setattr(http_capped.httpx, "stream", fake_stream)


def _result(payload):
    return {"jsonrpc": "2.0", "id": 3,
            "result": {"content": [{"type": "text", "text": json.dumps(payload)}]}}


def make_chain_post(calls, tools9=TOOLS9, fail_first_call_401=False,
                    token_resp=None):
    state = {"n_calls": 0}

    def fake_post(url, json=None, headers=None, timeout=None, data=None):  # noqa: A002
        body = json or {}
        method = body.get("method")
        if url == "https://auth.tophap.local/token":
            calls.append(("token-endpoint", None))
            return FakeResp(token_resp or {"access_token": "new-at"})
        if method == "initialize":
            calls.append(("rpc", "initialize"))
            return FakeResp({"jsonrpc": "2.0", "id": 1, "result": {}})
        if method == "tools/list":
            calls.append(("rpc", "tools/list"))
            return FakeResp({"jsonrpc": "2.0", "id": 2, "result": {
                "tools": [{"name": n} for n in tools9]}})
        if method == "tools/call":
            name = (body.get("params") or {}).get("name")
            state["n_calls"] += 1
            if fail_first_call_401 and state["n_calls"] == 1:
                calls.append(("rpc", f"tools/call:{name}:401"))
                return FakeResp({}, status=401)
            calls.append(("rpc", f"tools/call:{name}"))
            payload = {"find_property_by_address": {"geocodedAddress": "123 Main St, Tampa, FL 33602",
                                                    "partialMatch": False,
                                                    "match": {"attomId": 169551792,
                                                              "oneLine": "123 Main St, Tampa, FL 33602"}},
                       "get_property_detail": DETAIL,
                       "get_property_insights": INSIGHTS,
                       "get_property_cma": CMA,
                       "search_schools": SCHOOLS}.get(name, {})
            return FakeResp(_result(payload))
        if method == "notifications/initialized":
            return FakeResp({})
        return FakeResp({"jsonrpc": "2.0", "id": 0,
                         "error": {"message": "unknown"}}, status=400)

    return fake_post


def _enable(monkeypatch, calls, **kw):
    monkeypatch.setenv("TOPHAP_ENABLED", "1")
    monkeypatch.setenv("TOPHAP_ACCESS_TOKEN", "fake-at")
    _patch_http(monkeypatch, make_chain_post(calls, **kw))
    monkeypatch.setattr(tophap, "write_dotenv",
                        lambda updates: calls.append(("dotenv", sorted(updates))))


# ---------- 开关与降级 ----------

def test_disabled_never_calls_http(monkeypatch):
    calls = []
    _patch_http(monkeypatch, make_chain_post(calls))
    out = tophap.enrich_address("123 Main St, Tampa, FL 33602")
    assert out["ok"] is False and out["fields"] == []
    assert calls == []


def test_missing_token_points_to_oauth_script(monkeypatch):
    monkeypatch.setenv("TOPHAP_ENABLED", "1")
    calls = []
    _patch_http(monkeypatch, make_chain_post(calls))
    out = tophap.enrich_address("123 Main St, Tampa, FL 33602")
    assert out["ok"] is False
    assert "tophap_oauth_setup.py" in out["note"]
    assert calls == []


# ---------- 主链路 ----------

def test_chain_calls_real_tools_in_order(monkeypatch):
    calls = []
    _enable(monkeypatch, calls)
    out = tophap.enrich_address("123 Main St, Tampa, FL 33602")
    assert out["ok"] is True
    seq = [c[1] for c in calls if c[0] == "rpc"]
    assert seq[0] == "initialize" and seq[1] == "tools/list"
    tool_seq = [c.split("tools/call:")[1] for c in seq if c.startswith("tools/call")]
    assert tool_seq[0] == "find_property_by_address"
    assert "get_property_detail" in tool_seq
    assert "get_property_insights" in tool_seq
    assert "get_property_cma" in tool_seq
    assert "find_property_by_address" in out["tool_used"]


def test_detail_mapping(monkeypatch):
    calls = []
    _enable(monkeypatch, calls)
    out = tophap.enrich_address("123 Main St, Tampa, FL 33602")
    by_key = {f["key"]: f for f in out["fields"]}
    assert by_key["building_sf"]["value"] == 2800
    assert by_key["lot_sf"]["value"] == 6000
    assert by_key["year_built"]["value"] == 1998
    assert by_key["beds"]["value"] == 4
    assert by_key["neighborhood"]["value"] == "Tampa Heights"
    assert by_key["tophap_value"]["value"] == 500000
    assert by_key["tophap_value"]["confidence"] == "中"
    assert by_key["tophap_value_range"]["value"] == [450000.0, 550000.0]
    assert by_key["taxes_annual"]["value"] == 9000
    assert by_key["tax_assessed_value"]["value"] == 480000
    assert by_key["market_value"]["value"] == 510000
    assert by_key["loan_positions"]["value"] == 2
    assert by_key["building_sf"]["confidence"] == "高"


def test_insights_mapping(monkeypatch):
    calls = []
    _enable(monkeypatch, calls)
    out = tophap.enrich_address("123 Main St, Tampa, FL 33602")
    by_key = {f["key"]: f for f in out["fields"]}
    assert by_key["last_sale_price"]["value"] == 440000
    assert by_key["last_sale_date"]["value"] == "2022-05-01"
    assert len(by_key["price_history"]["value"]) == 1
    assert by_key["tophap_schools"]["value"][0]["name"] == "PS 101"
    assert by_key["school_district"]["value"] == "Hillsborough County"
    assert "75000" in by_key["tophap_community"]["display"].replace(",", "")


def test_cma_mapping(monkeypatch):
    calls = []
    _enable(monkeypatch, calls)
    out = tophap.enrich_address("123 Main St, Tampa, FL 33602")
    by_key = {f["key"]: f for f in out["fields"]}
    comps = by_key["tophap_comps"]
    assert comps["confidence"] == "中"
    assert len(comps["value"]) == 2
    assert comps["value"][0]["address"] == "124 Main St, Tampa"
    assert comps["value"][0]["price"] == 495000
    assert "recorded sales" in comps["note"]
    trend = by_key["tophap_market_trend"]
    assert len(trend["value"]) == 2
    assert trend["value"][-1]["med_sale_price"] == 440000


def test_schools_best_effort(monkeypatch):
    calls = []
    _enable(monkeypatch, calls)
    out = tophap.enrich_address("123 Main St, Tampa, FL 33602")
    by_key = {f["key"]: f for f in out["fields"]}
    assert by_key["tophap_schools"]["value"][0]["name"] == "PS 101"


def test_all_fields_carry_provenance(monkeypatch):
    calls = []
    _enable(monkeypatch, calls)
    out = tophap.enrich_address("123 Main St, Tampa, FL 33602")
    assert out["fields"]
    for f in out["fields"]:
        assert f["source"] == "TopHap MCP", f["key"]
        assert f["fetched_at"], f["key"]
        assert f["confidence"] in ("高", "中", "低"), f["key"]
        assert f["seller_claimed"] is False, f["key"]


def test_missing_cma_tool_skips_gracefully(monkeypatch):
    calls = []
    tools8 = [t for t in TOOLS9 if t != "get_property_cma"]
    _enable(monkeypatch, calls, tools9=tools8)
    out = tophap.enrich_address("123 Main St, Tampa, FL 33602")
    assert out["ok"] is True
    assert "tophap_comps" not in {f["key"] for f in out["fields"]}
    assert "get_property_cma" not in out["tool_used"]


def test_find_without_property_id_degrades(monkeypatch):
    calls = []
    monkeypatch.setenv("TOPHAP_ENABLED", "1")
    monkeypatch.setenv("TOPHAP_ACCESS_TOKEN", "fake-at")

    def fake_post(url, json=None, headers=None, timeout=None, data=None):  # noqa: A002
        body = json or {}
        if body.get("method") == "tools/list":
            return FakeResp({"jsonrpc": "2.0", "id": 2, "result": {
                "tools": [{"name": n} for n in TOOLS9]}})
        if body.get("method") == "tools/call":
            return FakeResp(_result({"candidates": []}))
        return FakeResp({"jsonrpc": "2.0", "id": 1, "result": {}})
    _patch_http(monkeypatch, fake_post)
    out = tophap.enrich_address("123 Main St, Tampa, FL 33602")
    assert out["ok"] is False and "attomId" in out["note"]


# ---------- 401 → 直接降级（不再 refresh） ----------

def test_401_degrades_with_reauth_note(monkeypatch):
    """401 → 不 refresh，直接降级，note 指回授权脚本；
    不调 token endpoint、不写 .env。"""
    calls = []
    _enable(monkeypatch, calls, fail_first_call_401=True)
    out = tophap.enrich_address("123 Main St, Tampa, FL 33602")
    assert out["ok"] is False
    assert "tophap_oauth_setup.py" in out["note"]
    assert ("token-endpoint", None) not in calls
    assert not any(c[0] == "dotenv" for c in calls)


def test_expired_token_status_reports_reauth(monkeypatch):
    """TOPHAP_TOKEN_EXPIRES_AT 已过 → status() 直接报过期，不发起 HTTP。"""
    calls = []
    monkeypatch.setenv("TOPHAP_ENABLED", "1")
    monkeypatch.setenv("TOPHAP_ACCESS_TOKEN", "fake-at")
    monkeypatch.setenv("TOPHAP_TOKEN_EXPIRES_AT", "1000")  # 1970，早已过期
    _patch_http(monkeypatch, make_chain_post(calls))
    st = tophap.status()
    assert st["token_expired"] is True
    assert "过期" in st["note"] and "tophap_oauth_setup.py" in st["note"]
    assert calls == []


def test_status_future_expiry_proceeds(monkeypatch):
    """过期时间戳在未来 → status() 正常走连通性检查。"""
    import time as _t
    calls = []
    monkeypatch.setenv("TOPHAP_ENABLED", "1")
    monkeypatch.setenv("TOPHAP_ACCESS_TOKEN", "fake-at")
    monkeypatch.setenv("TOPHAP_TOKEN_EXPIRES_AT", str(int(_t.time()) + 3600))
    _patch_http(monkeypatch, make_chain_post(calls))
    st = tophap.status()
    assert st["token_expired"] is False and st["reachable"] is True


def test_status_401_reports_reauth(monkeypatch):
    """无过期时间戳但 401 → status() 报授权失败并指回脚本。"""
    monkeypatch.setenv("TOPHAP_ENABLED", "1")
    monkeypatch.setenv("TOPHAP_ACCESS_TOKEN", "fake-at")

    def boom(*a, **k):
        raise tophap.MCPAuthError("TopHap 授权失败（401）：access token 无效或过期")
    monkeypatch.setattr(tophap, "discover_tools", boom)
    st = tophap.status()
    assert st["reachable"] is False
    assert "tophap_oauth_setup.py" in st["note"]


# ---------- .env 自动加载 ----------

def test_load_dotenv_loads_tophap_keys_only(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("TOPHAP_ACCESS_TOKEN=from-file\nOTHER=1\n# comment\n")
    monkeypatch.delenv("TOPHAP_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("OTHER", raising=False)
    monkeypatch.setattr(tophap, "dotenv_path", lambda: env_file)
    tophap._load_dotenv()
    assert os.environ["TOPHAP_ACCESS_TOKEN"] == "from-file"
    assert "OTHER" not in os.environ


def test_load_dotenv_does_not_override_env(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("TOPHAP_ACCESS_TOKEN=from-file\n")
    monkeypatch.setenv("TOPHAP_ACCESS_TOKEN", "from-shell")
    monkeypatch.setattr(tophap, "dotenv_path", lambda: env_file)
    tophap._load_dotenv()
    assert os.environ["TOPHAP_ACCESS_TOKEN"] == "from-shell"


# ---------- pipeline 集成 ----------

def test_pipeline_run_includes_tophap_when_enabled(monkeypatch):
    monkeypatch.setenv("TOPHAP_ENABLED", "1")
    monkeypatch.setenv("TOPHAP_ACCESS_TOKEN", "t")
    monkeypatch.setattr(rp, "ddg_search", lambda q, log, max_results=8: [])
    th_fields = [{"key": "tax_assessed_value", "label": "计税估值", "value": 480000,
                  "display": "$480,000", "source": "TopHap MCP", "source_url": "",
                  "fetched_at": "t", "confidence": "高", "seller_claimed": False,
                  "claim_label": "", "note": "公共记录", "status": "filled"}]
    monkeypatch.setattr(tophap, "enrich_address",
                        lambda address, log=None: {"ok": True, "fields": th_fields,
                                                   "tool_used": "find_property_by_address",
                                                   "note": "ok"})
    import app.providers as pv
    monkeypatch.setattr(pv.geocode, "geocode_state",
                        lambda a: {"state": None, "matched_address": None,
                                   "lat": None, "lng": None})
    d = rp.run_address_pipeline("123 Main St, Tampa, FL 33602")
    by_key = {f["key"]: f for f in d["fields"]}
    assert by_key["tax_assessed_value"]["source"] == "TopHap MCP"
    assert by_key["tophap_enrich_status"]["status"] == "filled"


def test_pipeline_run_degrades_when_tophap_off(monkeypatch):
    # TopHap 未启用 + 网页被反爬拦 + 无 RentCast key → 只有 Census 保底产出
    # 注：关掉地址缓存——同文件上一个测试已缓存同一地址的成功结果，
    # 这里要测的是"无缓存时"的降级链。
    import app.providers as pv
    _real_run_chain = pv.run_chain
    monkeypatch.setattr(
        pv, "run_chain",
        lambda address, log=None, providers=None:
            _real_run_chain(address, log, providers, use_cache=False))
    monkeypatch.setattr(rp, "ddg_search", lambda q, log, max_results=8: [])

    def fake_fetch(url, log):
        rp._log(log, "抓取", "blocked", "HTTP 403")
        return {"ok": False, "note": "blocked", "blocked": True}
    monkeypatch.setattr(rp, "fetch_page", fake_fetch)
    import app.providers as pv
    monkeypatch.setattr(pv.geocode, "geocode_state",
                        lambda a: {"state": "FL", "matched_address": "m",
                                   "lat": None, "lng": None})
    d = rp.run_address_pipeline("123 Main St, Tampa, FL 33602")
    by_key = {f["key"] for f in d["fields"]}
    assert "tophap_enrich_status" not in by_key
    assert by_key == {"state_confirmed"}  # 只有 Census 保底
    assert d["primary_provider"] == "Census"
    assert len(d["manual_needed"]) > 0


def test_merge_keeps_ddg_high_and_adds_tophap_unique(monkeypatch):
    calls = []
    _enable(monkeypatch, calls)
    th = tophap.enrich_address("123 Main St, Tampa, FL 33602")
    ddg = [{"key": "building_sf", "label": "建筑面积 SF", "value": 2100,
            "display": "2100 SF", "source": "county 网页", "source_url": "",
            "fetched_at": "t", "confidence": "高", "seller_claimed": False,
            "claim_label": "", "note": "", "status": "filled"}]
    merged = rp.merge_fields(ddg + th["fields"])
    by_key = {f["key"]: f for f in merged}
    assert by_key["building_sf"]["value"] == 2100  # 同可信度 tie，独立网页在前
    assert "tophap_comps" in by_key  # TopHap 独有字段并入
    assert "neighborhood" in by_key  # TopHap 独有字段并入


# ---------- status ----------

def test_status_disabled(monkeypatch):
    st = tophap.status()
    assert st["enabled"] is False and "TOPHAP_ENABLED" in st["note"]


def test_status_missing_token(monkeypatch):
    monkeypatch.setenv("TOPHAP_ENABLED", "1")
    st = tophap.status()
    assert st["enabled"] is True and st["configured"] is False
    assert "tophap_oauth_setup.py" in st["note"]


def test_status_core_ready(monkeypatch):
    calls = []
    _enable(monkeypatch, calls)
    st = tophap.status()
    assert st["reachable"] is True and st["core_ready"] is True
    assert "get_property_cma" in st["tools"]


def test_status_reports_missing_core_tool(monkeypatch):
    calls = []
    tools8 = [t for t in TOOLS9 if t != "get_property_cma"]
    _enable(monkeypatch, calls, tools9=tools8)
    st = tophap.status()
    assert st["reachable"] is True and st["core_ready"] is False
    assert "get_property_cma" in st["note"]


# ---------- OAuth 脚本纯函数 ----------

def _load_oauth_script():
    spec = importlib.util.spec_from_file_location(
        "tophap_oauth_setup", str(REPO / "tools" / "tophap_oauth_setup.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_oauth_parse_www_authenticate():
    mod = _load_oauth_script()
    h = ('Bearer resource_metadata="https://mcp.tophap.com/'
         '.well-known/oauth-protected-resource", error="invalid_token"')
    assert mod.parse_www_authenticate(h) == (
        "https://mcp.tophap.com/.well-known/oauth-protected-resource")
    assert mod.parse_www_authenticate("") is None


def test_oauth_pkce_pair_verifies():
    import base64
    import hashlib
    mod = _load_oauth_script()
    verifier, challenge = mod.pkce_pair()
    expect = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert challenge == expect and len(verifier) >= 43


def test_oauth_build_authorize_url():
    mod = _load_oauth_script()
    url = mod.build_authorize_url(
        {"authorization_endpoint": "https://auth.tophap.com/authorize"},
        "cid-1", "CHAL", "STATE1", scope="openid")
    assert url.startswith("https://auth.tophap.com/authorize?")
    assert "code_challenge=CHAL" in url and "code_challenge_method=S256" in url
    assert "client_id=cid-1" in url and "state=STATE1" in url


def test_status_endpoint_trims_info_surface(monkeypatch):
    """匿名 /api/tophap/status 只回布尔与计数：无 MCP 地址、无工具清单（2026-10-27 裁定收口）。"""
    from fastapi.testclient import TestClient

    from app.main import app
    from app.services import tophap as svc_tophap

    full = {"enabled": True, "configured": True, "mcp_url": "https://mcp.example.invalid/api",
            "reachable": True, "tools": ["find_property_by_address", "search_properties"],
            "core_ready": True, "token_expired": False, "note": "MCP 连通",
            "operational": True, "access_state": "ok"}
    monkeypatch.setattr(svc_tophap, "status", lambda: dict(full))
    r = TestClient(app).get("/api/tophap/status")
    assert r.status_code == 200
    body = r.json()
    assert body == {"enabled": True, "configured": True, "reachable": True,
                    "core_ready": True, "token_expired": False, "tools_count": 2,
                    "operational": True, "access_state": "ok"}
    assert "mcp" not in r.text and "find_property_by_address" not in r.text


def test_write_dotenv_roundtrip(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("A=1\nTOPHAP_ACCESS_TOKEN=old\n")
    monkeypatch.setattr(tophap, "dotenv_path", lambda: env_file)
    tophap.write_dotenv({"TOPHAP_ACCESS_TOKEN": "new", "TOPHAP_CLIENT_ID": "c"})
    content = env_file.read_text()
    assert "A=1" in content and "TOPHAP_ACCESS_TOKEN=new" in content
    assert "old" not in content and "TOPHAP_CLIENT_ID=c" in content


# ---------- 访问类结构化错误透传（配额耗尽 limit_reached 等） ----------

LIMIT = {"access": "limit_reached", "freeCalls": {"used": 25, "limit": 25},
         "message": "Free call limit reached"}
LIMIT_TEXT = "TopHap 配额耗尽 limit_reached（25/25）"


def _fresh_access_state(monkeypatch):
    monkeypatch.setattr(tophap, "_ACCESS_STATE",
                        {"state": "unknown", "at": None, "used": None, "limit": None})


def _enable_with_payloads(monkeypatch, overrides):
    """全链 fake，overrides={tool_name: payload} 覆盖指定 tool 的回包。"""
    calls = []
    _enable(monkeypatch, calls)
    base = make_chain_post(calls)

    def fake_post(url, json=None, headers=None, timeout=None, data=None):  # noqa: A002
        body = json or {}
        name = (body.get("params") or {}).get("name")
        if body.get("method") == "tools/call" and name in overrides:
            calls.append(("rpc", f"tools/call:{name}"))
            return FakeResp(_result(overrides[name]))
        return base(url, json=json, headers=headers, timeout=timeout, data=data)
    _patch_http(monkeypatch, fake_post)
    return calls


def test_find_limit_reached_surfaces_real_cause(monkeypatch):
    """find 回 limit_reached：note 报配额耗尽原值与 used/limit，不再报"未返回 attomId"。"""
    _fresh_access_state(monkeypatch)
    _enable_with_payloads(monkeypatch, {"find_property_by_address": LIMIT})
    log = []
    out = tophap.enrich_address("123 Main St, Tampa, FL 33602", log)
    assert out["ok"] is False and out["fields"] == []
    assert out["note"] == LIMIT_TEXT
    assert "attomId" not in out["note"]
    assert any(e["status"] == "failed" and e["note"] == LIMIT_TEXT for e in log)
    assert tophap.access_state()["state"] == "limit_reached"


def test_provider_chain_log_uses_same_access_text(monkeypatch):
    """provider 链日志与 enrich note 同一原文。"""
    from app import providers as pv
    _fresh_access_state(monkeypatch)
    _enable_with_payloads(monkeypatch, {"find_property_by_address": LIMIT})
    log = []
    res = pv.TophapProvider().enrich("123 Main St, Tampa, FL 33602", log)
    assert res["ok"] is False and res["note"] == LIMIT_TEXT
    chain = pv.run_chain("123 Main St, Tampa, FL 33602", [],
                         providers=[pv.TophapProvider()])
    th = [r for r in chain["provider_results"] if r["provider"] == "TopHap MCP"][0]
    assert th["status"] == "failed" and th["note"] == LIMIT_TEXT
    assert any(e["step"] == "TopHap MCP" and e["note"] == LIMIT_TEXT
               for e in chain["log"])


def test_all_data_legs_limit_reached_fails_chain(monkeypatch):
    """find 成功但 detail/insights/cma 全回 limit_reached：整链按访问类错误失败。"""
    _fresh_access_state(monkeypatch)
    _enable_with_payloads(monkeypatch, {"get_property_detail": LIMIT,
                                        "get_property_insights": LIMIT,
                                        "get_property_cma": LIMIT,
                                        "search_schools": LIMIT})
    out = tophap.enrich_address("123 Main St, Tampa, FL 33602", [])
    assert out["ok"] is False and out["note"] == LIMIT_TEXT


def test_mid_chain_limit_keeps_earlier_fields(monkeypatch):
    """detail 成功、cma 回 limit_reached：保留已得字段，note 与日志显名访问类错误。"""
    _fresh_access_state(monkeypatch)
    _enable_with_payloads(monkeypatch, {"get_property_cma": LIMIT})
    log = []
    out = tophap.enrich_address("123 Main St, Tampa, FL 33602", log)
    assert out["ok"] is True and out["fields"]
    assert LIMIT_TEXT in out["note"]
    assert any(e["status"] == "failed" and e["note"] == LIMIT_TEXT for e in log)


def test_normal_access_value_parses_normally(monkeypatch):
    """回包带正常 access 值（ok）时走原解析路径，字段不变。"""
    _fresh_access_state(monkeypatch)
    detail_ok = dict(DETAIL, access="ok")
    calls = _enable_with_payloads(monkeypatch, {"get_property_detail": detail_ok})
    out = tophap.enrich_address("123 Main St, Tampa, FL 33602", [])
    assert out["ok"] is True
    assert "beds" in {f["key"] for f in out["fields"]}
    assert calls
    assert tophap.access_state()["state"] == "ok"


def test_status_operational_unknown_before_any_billed_call(monkeypatch):
    """尚无计费调用：access_state=unknown，operational 按其余因素判（不默认判红）。"""
    _fresh_access_state(monkeypatch)
    _enable(monkeypatch, [])
    st = tophap.status()
    assert st["access_state"] == "unknown"
    assert st["operational"] is True
    for k in ("enabled", "configured", "mcp_url", "reachable", "tools",
              "core_ready", "token_expired", "note"):
        assert k in st


def test_status_not_operational_after_limit_reached(monkeypatch):
    """握手全绿但最近一次计费调用 limit_reached：operational=False。"""
    _fresh_access_state(monkeypatch)
    _enable_with_payloads(monkeypatch, {"find_property_by_address": LIMIT})
    tophap.enrich_address("123 Main St, Tampa, FL 33602", [])
    st = tophap.status()
    assert st["reachable"] is True and st["core_ready"] is True
    assert st["access_state"] == "limit_reached"
    assert st["operational"] is False
    assert LIMIT_TEXT in st["note"]


def test_status_recovers_after_successful_billed_call(monkeypatch):
    _fresh_access_state(monkeypatch)
    _enable_with_payloads(monkeypatch, {"find_property_by_address": LIMIT})
    tophap.enrich_address("123 Main St, Tampa, FL 33602", [])
    _enable(monkeypatch, [])
    tophap.enrich_address("123 Main St, Tampa, FL 33602", [])
    st = tophap.status()
    assert st["access_state"] == "ok" and st["operational"] is True


def test_status_disabled_not_operational(monkeypatch):
    _fresh_access_state(monkeypatch)
    st = tophap.status()
    assert st["operational"] is False and st["access_state"] == "unknown"



def test_access_state_guard_billed_call_sets_ok(monkeypatch):
    """守卫对一（台账第 97 项）：不走 _fresh 的计费链用例确实会把状态写成 ok。

    本对用例按文件顺序执行：对一制造写入，对二断言下一测开始时已被隔离恢复。
    """
    calls = []
    _enable(monkeypatch, calls)
    out = tophap.enrich_address("123 Main St, Tampa, FL 33602", [])
    assert out["ok"] is True
    assert tophap.access_state()["state"] == "ok"


def test_access_state_guard_next_test_starts_unknown():
    """守卫对二：第 97 项——上一测的计费写入不得泄漏进本测（autouse 恢复）。"""
    assert tophap.access_state()["state"] == "unknown"


def test_status_endpoint_exposes_operational(monkeypatch):
    """匿名 /api/tophap/status 透传 status() 的 operational/access_state（同值）。"""
    from fastapi.testclient import TestClient

    from app.main import app

    _fresh_access_state(monkeypatch)
    st = tophap.status()
    body = TestClient(app).get("/api/tophap/status").json()
    assert body["operational"] is st["operational"] is False
    assert body["access_state"] == st["access_state"] == "unknown"
