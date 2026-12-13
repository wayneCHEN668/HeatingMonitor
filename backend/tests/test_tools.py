"""设计文档其余工具：数据查询补充、分析诊断、预测仿真优化、操作引导、接入实施；含范围与权限、MCP 调用。"""
import asyncio

import numpy as np
import pytest
from fastapi.testclient import TestClient
from mcp import Client

from app.main import S, app
from mcp_server import HeatnetAPI, build_server


def H(tok):
    return {"Authorization": f"Bearer {tok}"}


def login(c, u, pw):
    return c.post("/api/auth/login", json={"username": u, "password": pw}).json()["data"]["token"]


@pytest.fixture(scope="module")
def tc():
    with TestClient(app) as c:
        c.s = {u: H(login(c, u, pw)) for u, pw in [("dispatcher", "disp123"), ("zhao", "zhao123"), ("admin", "admin123"),
                                                   ("service", "svc123")]}
        r = c.post("/api/auth/agent-tokens", headers=c.s["dispatcher"], json={"agent": "工具测试", "profile": "dispatch"})
        c.agent = r.json()["data"]["token"]
        yield c


def get(tc, who, url, **params):
    r = tc.get(url, headers=tc.s[who], params=params)
    assert r.status_code == 200, r.text
    return r.json()["data"]


# ---------------------------------------------------------------- 数据查询
def test_topology_asset_query(tc):
    t = get(tc, "dispatcher", "/api/data/topology")
    assert len(t["sources"]) == 3 and len(t["stations"]) == 13 and len(t["edges"]) == 13
    assert len(get(tc, "zhao", "/api/data/topology")["stations"]) == 4
    a = get(tc, "dispatcher", "/api/data/assets/ST02")
    assert a["design"]["design_load_kw"] == 10000 and a["points"]["total"] >= 25 and a["households"] > 0
    assert any(e["type"] == "valve" for e in a["equipment"])
    assert tc.get("/api/data/assets/ST01", headers=tc.s["zhao"]).status_code == 403
    q = get(tc, "dispatcher", "/api/data/query", objects="ST01,HS01", metrics="heat_gj", days=3, grain="day")
    df = S.store.stations["ST01"]
    first = df.loc[df.index.normalize() == df.index.normalize()[-1]]
    assert q["series"][0]["values"][-1] == pytest.approx(round(first["heat_gj"].sum(), 3), rel=1e-6)
    r = tc.get("/api/data/query", headers=tc.s["dispatcher"], params={"objects": "HS01", "metrics": "tin"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "BAD_METRIC"
    rt = get(tc, "dispatcher", "/api/data/room-temp-stats", scope="HS02", days=7)
    assert sum(x["households"] for x in rt["households_now"]["distribution"]) == rt["households_now"]["total"]
    assert rt["stations"][0]["station_id"] == "ST10"                     # 达标率最低


def test_query_data_ref_feeds_viz(tc):
    ref = "/api/data/query?objects=ST01,ST02&metrics=tin&days=5&grain=day"
    r = tc.post("/api/viz", headers=tc.s["dispatcher"], json={"mode": "chart", "title": "两站室温", "spec": {
        "type": "line", "series": [{"data_ref": ref, "field": "ST01.tin"}, {"data_ref": ref, "field": "ST02.tin"}]}})
    assert r.status_code == 200, r.text
    d = get(tc, "dispatcher", f"/api/viz/{r.json()['data']['viz_id']}")
    assert len(d["series_data"]) == 2 and len(d["x"]) >= 5


# ---------------------------------------------------------------- 分析诊断
def test_compliance_compare(tc):
    c = get(tc, "dispatcher", "/api/analysis/compliance", scope="NET", days=7)
    assert c["stations"][0]["station_id"] == "ST10" and c["stations"][0]["compliance"] < 50
    o = get(tc, "dispatcher", "/api/analysis/compare", objects="ST01,ST02,ST10", metrics="norm_heat,tin", days=7)
    assert o["mode"] == "objects" and {r["rank"] for r in o["rows"] if r["metric"] == "tin"} == {1, 2, 3}
    p = get(tc, "dispatcher", "/api/analysis/compare", objects="ST02", metrics="norm_heat", days=7,
            base_start="2025-11-20", base_end="2025-11-27")
    assert p["mode"] == "periods" and p["rows"][0]["p_value"] is not None


def test_hydraulic_health_root_cause(tc):
    h = get(tc, "dispatcher", "/api/analysis/hydraulic", source_id="HS02")
    st = {r["station_id"]: r for r in h["stations"]}
    assert st["ST10"]["state"] == "欠流" and st["ST10"]["x"] < 0.85            # 远端站：资用压差衰减大
    assert st["ST09"]["state"] == "过流"
    assert tc.get("/api/analysis/hydraulic", headers=tc.s["zhao"], params={"source_id": "HS01"}).status_code == 403
    e = get(tc, "dispatcher", "/api/analysis/health", scope="NET", days=14)
    by = {r["station_id"]: r for r in e["stations"]}
    assert any(i["part"] == "测温/计量" for i in by["ST03"]["issues"])          # 注入的回水测温漂移
    assert not any(i["part"] == "换热器" for i in by["ST03"]["issues"])          # 测量不可信时不误判结垢
    assert any(i["part"] == "二网/补水" for i in by["ST07"]["issues"])          # 注入的二网泄漏
    assert by["ST01"]["score"] >= 90
    rc = {sid: get(tc, "dispatcher", f"/api/analysis/root-cause/{sid}") for sid in ("ST07", "ST03", "ST10")}
    assert rc["ST07"]["symptom"] == "makeup_high" and rc["ST07"]["hypotheses"][0]["cause"] == "二网泄漏"
    assert rc["ST03"]["hypotheses"][0]["cause"] == "一次回水测温漂移"
    assert rc["ST10"]["symptom"] == "tin_low" and "水力失调" in rc["ST10"]["hypotheses"][0]["cause"]


# ---------------------------------------------------------------- 预测、仿真、优化
def test_predict_whatif_hydraulic_sim(tc):
    p = get(tc, "dispatcher", "/api/predict/complaints", scope="NET", horizon=24)
    assert p["stations"][0]["station_id"] == "ST10" and p["assumptions"]
    w = tc.post("/api/sim/whatif", headers=tc.s["dispatcher"], json={"scope": "HS02", "tout_delta": -10}).json()["data"]
    assert all(r["heat_mw"]["delta"] > 0 for r in w["stations"])                # 降温 → 各站热量增加
    w = tc.post("/api/sim/whatif", headers=tc.s["dispatcher"], json={"scope": "ST10", "stations": {"ST10": {"curve_offset": 3}}}).json()["data"]
    assert w["stations"][0]["tin"]["delta"] > 0.5
    assert tc.post("/api/sim/whatif", headers=tc.s["zhao"], json={"scope": "NET", "stations": {"ST01": {"curve_offset": 1}}}).status_code == 403
    base = tc.post("/api/sim/hydraulic", headers=tc.s["dispatcher"], json={"source_id": "HS02"}).json()["data"]
    assert base["calibration_error_pct"] < 0.1
    assert all(abs(r["g1_tph"]["delta_pct"]) < 0.5 for r in base["stations"])  # 无变化时复现当前工况
    h = tc.post("/api/sim/hydraulic", headers=tc.s["dispatcher"], json={"source_id": "HS02", "valves": {"ST09": 40}}).json()["data"]
    others = [r for r in h["stations"] if r["station_id"] != "ST09"]
    assert all(r["g1_tph"]["delta_pct"] > 0 for r in others)                  # 关小一站，其余站流量增加（水力耦合）
    pmp = tc.post("/api/sim/hydraulic", headers=tc.s["dispatcher"], json={"source_id": "HS02", "pump_speed_pct": 85}).json()["data"]
    st10 = next(r for r in pmp["stations"] if r["station_id"] == "ST10")
    assert st10["tin_steady"]["scenario"] < st10["tin_steady"]["base"]


def test_optimize_dispatch(tc):
    o = get(tc, "dispatcher", "/api/optimize/dispatch", source_id="HS03")
    assert o["optimized"] and o["cost"]["optimized_yuan"] <= o["cost"]["baseline_yuan"] + 1
    assert len(o["schedule"]) == 24 and all(r["soc_pct"] <= 100.01 for r in o["schedule"])
    for r in o["schedule"]:                                                    # 逐时供需平衡
        assert r["hp_mw"] + r["eb_mw"] + r["discharge_mw"] - r["charge_mw"] == pytest.approx(r["demand_mw"], abs=0.05)
    g = get(tc, "dispatcher", "/api/optimize/dispatch", source_id="HS02")
    assert g["optimized"] and g["cost"]["optimized_yuan"] <= g["cost"]["baseline_yuan"] + 1
    assert all(r["part_load_pct"] <= 100.01 for r in g["schedule"])
    chp = get(tc, "dispatcher", "/api/optimize/dispatch", source_id="HS01")      # 热电联产首站转到热电协同优化
    assert chp["optimized"] and chp["data_basis"] == "simulated" and chp["assumptions"]


# ---------------------------------------------------------------- 热电协同（optimize_power_heat）
def _chp_hour(cfg, D, price):
    """单小时穷举：枚举两台机组的供热分配与各自发电功率，求“燃料 − 售电”最小值（与 LP 对照）。"""
    from app.services import chp
    g1, g2 = cfg["units"]
    pk = chp._peak_cost_per_mwh(cfg)
    best = float("inf")
    for q2 in np.linspace(*chp.q_range(g2), 131):
        for peak in (0.0,):
            q1 = D - q2 - peak
            iv1, iv2 = chp.p_interval_at(g1, q1), chp.p_interval_at(g2, q2)
            if iv1 is None or iv2 is None:
                continue
            for p1 in np.linspace(*iv1, 201):
                for p2 in np.linspace(*iv2, 3):
                    cost = (float(chp.coal(g1, p1, q1) + chp.coal(g2, p2, q2)) * cfg["prices"]["coal_yuan_per_t"]
                            + peak * pk - 1000 * price * (p1 + p2))
                    best = min(best, cost)
    return best


def test_power_heat_lp_matches_brute_force():
    from app.services import chp
    cfg = chp.load_config()
    for D, price in [(30.0, 0.19), (30.0, 0.57), (45.0, 0.38), (20.0, 0.19)]:
        opt = chp.optimize_plan(cfg, np.array([D]), np.array([price]))
        assert opt["ok"] and not chp.check_feasible(cfg, opt, np.array([D]))
        true = chp.evaluate(cfg, opt, np.array([price]))["net_cost_yuan"]
        brute = _chp_hour(cfg, D, price)
        assert true <= brute + 5, (D, price, true, brute)          # LP 不劣于穷举（穷举网格有离散误差）
        assert true >= brute - 60, (D, price, true, brute)         # 也不会“好得不可能”


def test_power_heat_follows_price_and_beats_baseline():
    from app.services import chp
    cfg = chp.load_config()
    T = 24
    labels = [f"12-14 {h:02d}:00" for h in range(T)]
    D = 31 + 4 * np.cos((np.arange(T) - 5) / 24 * 2 * np.pi)
    r = chp.run(cfg, D, labels, "测试")
    c = r["cost"]
    for k in ("baseline", "optimized"):
        x = c[k]
        assert x["net_cost_yuan"] == pytest.approx(x["coal_yuan"] + x["gas_yuan"] - x["revenue_yuan"], abs=2)
    gap = abs(c["lp_vs_true_gap_yuan"]) + 2
    assert all(s["saving_yuan"] >= -gap for s in r["baseline_sensitivity"])      # 对任何基准位置都不劣
    bp = r["by_price_period"]
    assert bp["谷"]["power_opt_mwh"] < bp["谷"]["power_rule_mwh"] and bp["峰"]["power_opt_mwh"] > bp["峰"]["power_rule_mwh"]
    for row in r["schedule"]:                                                    # 热平衡
        assert row["G1_q"] + row["G2_q"] + row["peak_mw"] == pytest.approx(row["demand_mw"], abs=0.05)
    # 电价极低 → 电出力压到最低；极高 → 接近最大
    lo = chp.optimize_plan(cfg, D, np.full(T, 0.01))
    hi = chp.optimize_plan(cfg, D, np.full(T, 3.0))
    base = chp.baseline(cfg, D)
    assert lo["P"].sum() < base["P"].sum() < hi["P"].sum()
    assert not chp.check_feasible(cfg, lo, D) and not chp.check_feasible(cfg, hi, D)
    # 超出总供热能力 → 明确报错
    with pytest.raises(chp.ChpError) as e:
        chp.run(cfg, np.full(T, 200.0), labels, "测试")
    assert e.value.code == "OVER_CAPACITY"


def test_power_heat_config_validation(tmp_path, monkeypatch):
    from app.services import chp
    src = chp.CONFIG_PATH.read_text(encoding="utf-8")
    bad = tmp_path / "bad.toml"
    bad.write_text(src.replace("[[0.0, 15.0], [0.0, 30.0], [40.0, 24.0], [40.0, 16.0], [27.27, 10.91]]",
                               "[[0.0, 15.0], [40.0, 24.0], [0.0, 30.0], [40.0, 16.0]]"), encoding="utf-8")
    with pytest.raises(chp.ChpError, match="凸多边形"):
        chp.load_config(bad)
    bad.write_text(src.replace("b2 = 0.0012", "b2 = -0.001"), encoding="utf-8")
    with pytest.raises(chp.ChpError, match="煤耗"):
        chp.load_config(bad)
    # 用环境变量替换配置（模拟拿到真实机组数据后替换）：改电价后结果随之变化
    alt = tmp_path / "alt.toml"
    alt.write_text(src.replace('data_basis = "simulated"', 'data_basis = "measured"').replace("valley = 0.19", "valley = 0.30"),
                   encoding="utf-8")
    monkeypatch.setenv("HEATNET_CHP_CONFIG", str(alt))
    cfg = chp.load_config()
    assert cfg["meta"]["data_basis"] == "measured" and cfg["prices"]["feed_in"]["valley"] == 0.30


def test_power_heat_api(tc):
    r = tc.get("/api/optimize/power-heat", headers=tc.s["dispatcher"], params={"source_id": "HS01", "horizon": 24}).json()
    assert r["ok"] and r["warnings"] and "假设" in r["warnings"][0] and r["confidence"] <= 0.5
    d = r["data"]
    assert d["optimized"] and len(d["schedule"]) == 24 and {u["id"] for u in d["units"]} == {"G1", "G2"}
    assert tc.get("/api/optimize/power-heat", headers=tc.s["dispatcher"], params={"source_id": "HS02"}).json()["error"]["code"] == "NOT_CHP"
    assert tc.get("/api/optimize/power-heat", headers=tc.s["zhao"], params={"source_id": "HS01"}).status_code == 403
    assert tc.get("/api/optimize/power-heat", headers=tc.s["service"], params={"source_id": "HS01"}).status_code == 403


# ---------------------------------------------------------------- 引导与接入实施
def test_guides(tc):
    rows = get(tc, "service", "/api/guides")
    allowed = {r["task"]: r["allowed"] for r in rows}
    assert allowed["register_request"] and not allowed["approve_command"]
    g = get(tc, "dispatcher", "/api/guides/climate_curve")
    assert g["link"] == "/guide/climate_curve" and len(g["steps"]) == 4
    assert tc.get("/api/guides/nosuch", headers=tc.s["dispatcher"]).status_code == 404


def test_point_mapping_and_quality(tc):
    raw = [{"field_tag": "X.AI01", "description": "一网供水温度", "unit": "℃"},
           {"field_tag": "X.AI02", "description": "一网回水压力", "unit": "kPa"},
           {"field_tag": "X.AI03", "description": "电动调节阀阀位反馈", "unit": "%"},
           {"field_tag": "X.AI09", "description": "备用", "unit": ""}]
    r = tc.post("/api/onboard/map-points", headers=tc.s["dispatcher"], json={"object_id": "ST08", "points": raw}).json()["data"]
    s = {x["field_tag"]: x for x in r["points"]}
    assert s["X.AI01"]["suggestion"]["metric"] == "ts1" and s["X.AI01"]["status"] == "auto"
    assert s["X.AI02"]["suggestion"]["metric"] == "p1r" and s["X.AI02"]["suggestion"]["scale"] == 0.001
    assert s["X.AI09"]["status"] == "review"
    items = [{"tag": "ST08.ts1", "field_tag": "X.AI01", "scale": 1.0}]
    assert tc.post("/api/onboard/map-points/confirm", headers=tc.s["dispatcher"], json={"items": items}).status_code == 403
    v0 = S.ingest.version
    ok = tc.post("/api/onboard/map-points/confirm", headers=tc.s["admin"], json={"items": items}).json()["data"]
    assert ok["version"] == v0 + 1 and S.ingest.points["ST08.ts1"]["field_tag"] == "X.AI01"
    q = get(tc, "dispatcher", "/api/onboard/quality/ST03", days=7)
    assert any("热量偏差" in i["text"] for i in q["issues"]) and q["score"] < 100
    assert get(tc, "dispatcher", "/api/onboard/quality/ST01", days=7)["score"] >= 90


# ---------------------------------------------------------------- MCP
def test_mcp_new_tools(tc):
    async def s(c):
        names = {t.name for t in (await c.list_tools()).tools}
        hyd = (await c.call_tool("analyze_hydraulic_imbalance", {"source_id": "HS02"})).structured_content
        q = (await c.call_tool("data_query_metrics", {"objects": ["ST07"], "metrics": ["water_t"], "days": 5})).structured_content
        v = (await c.call_tool("viz_render", {"mode": "chart", "data_ref": q["data_ref"], "fields": ["ST07.water_t"]})).structured_content
        g = (await c.call_tool("guide_show_steps", {"task": "approve_command"})).structured_content
        rc = (await c.call_tool("analyze_root_cause", {"station_id": "ST07"})).structured_content
        return names, hyd, q, v, g, rc

    async def run():
        async with Client(build_server(HeatnetAPI(client=tc, token=tc.agent))) as c:
            return await s(c)

    names, hyd, q, v, g, rc = asyncio.run(run())
    new = {"data_get_topology", "data_get_asset", "data_query_metrics", "data_get_room_temp_stats",
           "analyze_room_temp_compliance", "analyze_compare", "analyze_hydraulic_imbalance", "analyze_equipment_health",
           "analyze_root_cause", "predict_complaints", "sim_scenario_whatif", "sim_hydraulic_thermal", "optimize_dispatch",
           "guide_show_steps", "onboard_map_points", "onboard_check_data_quality"}
    assert new <= names
    assert hyd["ok"] and "北站家园站" in hyd["summary"]
    assert q["ok"], q
    assert q["data_ref"].startswith("/api/data/query") and "values" not in str(q["data"])
    assert v["ok"] and v["data"]["link"].startswith("/viz/")
    assert g["ok"] and g["data"]["link"] == "/guide/approve_command"
    assert rc["ok"] and rc["warnings"]


# ---------------------------------------------------------------- 生产部署：后端托管前端
def test_spa_served_by_backend(tc):
    from pathlib import Path
    dist = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    if not (dist / "index.html").is_file():
        pytest.skip("前端未构建（npm run build）")
    r = tc.get("/stations/ST01")                       # 前端路由回退到 index.html
    assert r.status_code == 200 and "<div id=\"app\"" in r.text
    asset = next((dist / "assets").glob("*.js")).name
    assert tc.get(f"/assets/{asset}").status_code == 200
    r = tc.get("/api/no-such-endpoint")                # API 路径不回退
    assert r.status_code == 404 and "<html" not in r.text.lower()
    assert tc.get("/api/health").json()["ok"] is True
