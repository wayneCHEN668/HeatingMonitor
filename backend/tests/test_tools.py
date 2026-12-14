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
    # 机组启停：逐台给出启停序列，满足最小负荷与最短运行/停机时间
    from app.services import uc
    assert o["model"] == "uc_heatpump" and {u["id"] for u in o["units"]} == {"HP1", "HP2", "EB1"}
    assert g["model"] == "uc_boiler" and {u["id"] for u in g["units"]} == {"B1", "B2", "B3"}
    for res in (o, g):
        for u in res["units"]:
            on = [r[f"{u['id']}_on"] for r in res["schedule"]]
            q = [r[f"{u['id']}_q"] for r in res["schedule"]]
            if u["commit"]:
                assert not uc.check_commitment(on, u["init_on"], 24, u["min_up_h"], u["min_down_h"])
            assert all(y >= u["cap_mw"] * u["min_load_pct"] / 100 - 0.01 for x, y in zip(on, q) if x)
            assert all(y <= 0.01 for x, y in zip(on, q) if not x)
    assert all(r["boilers_opt"] == r["B1_on"] + r["B2_on"] + r["B3_on"] for r in g["schedule"])
    w = tc.get("/api/optimize/dispatch", headers=tc.s["dispatcher"], params={"source_id": "HS03"}).json()
    assert w["warnings"] and "假设" in w["warnings"][0]
    chp = get(tc, "dispatcher", "/api/optimize/dispatch", source_id="HS01")      # 热电联产首站转到热电协同优化
    assert chp["optimized"] and chp["data_basis"] == "simulated" and chp["assumptions"]


# ---------------------------------------------------------------- 机组启停（uc）与热泵 COP 模型
def _uc_units(src_id, T, price_elec=None, ts1=None, tout=None, **over):
    from app import plant
    from app.config import SOURCE_BY_ID
    from app.services import uc
    cfg = plant.load_config()
    units = uc.build_units(SOURCE_BY_ID[src_id], cfg, T=T, price_elec=np.full(T, 0.68) if price_elec is None else price_elec,
                           ts1=np.full(T, 70.0) if ts1 is None else ts1, tout=np.full(T, -5.0) if tout is None else tout,
                           init_on={})
    for u in units:
        for k, v in over.get(u.id, {}).items():
            setattr(u, k, v)
    return units


def _pwl_cost(u, q, t):
    return u.cap * u.scale[t] * u.price[t] * float(np.interp(q / u.cap, u.r, u.g))


def _uc_brute(units, D):
    """穷举所有启停组合（检查最短运行/停机），每小时在分段线性曲线的断点上精确求经济分配。"""
    import itertools

    from app.services import uc
    T, best = len(D), float("inf")
    for bits in itertools.product((0, 1), repeat=len(units) * T):
        on = np.array(bits).reshape(len(units), T)
        if any(uc.check_commitment(on[i], u.init_on, u.init_h, u.min_up, u.min_down) for i, u in enumerate(units)):
            continue
        total = sum((uc.count_starts(on[i], u.init_on) + uc.terminal_restart(on[i], u.init_on)) * u.start_cost
                    for i, u in enumerate(units))
        for t in range(T):
            run = [u for i, u in enumerate(units) if on[i, t]]
            if not run:
                total = total if D[t] == 0 else float("inf")
                continue
            if len(run) == 1:
                u = run[0]
                total += _pwl_cost(u, D[t], t) if u.rmin * u.cap - 1e-9 <= D[t] <= u.cap + 1e-9 else float("inf")
                continue
            a, b = run                                                       # 两台：最优点在某台的断点或边界上
            cands = list(a.r * a.cap) + list(D[t] - b.r * b.cap)
            ok = [q for q in cands if a.rmin * a.cap - 1e-9 <= q <= a.cap + 1e-9
                  and b.rmin * b.cap - 1e-9 <= D[t] - q <= b.cap + 1e-9]
            total += min((_pwl_cost(a, q, t) + _pwl_cost(b, D[t] - q, t) for q in ok), default=float("inf"))
        best = min(best, total)
    return best


def test_uc_matches_brute_force():
    from app.services import uc
    D = np.array([10.0, 20.0, 12.0, 25.0, 9.0])
    for over in ({"B1": {"init_on": True}, "B2": {"init_on": False}},
                 {"B1": {"init_on": True, "min_up": 1, "min_down": 1, "start_cost": 0.0}, "B2": {"init_on": True, "init_h": 1}},
                 {"B1": {"init_on": False, "init_h": 1}, "B2": {"init_on": True, "start_cost": 5000.0}}):
        units = _uc_units("HS02", len(D), **over)[:2]
        plan = uc.solve(units, D, gap=1e-9)
        assert plan["ok"] and not uc.check(units, plan, D)
        assert plan["objective"] == pytest.approx(_uc_brute(units, D), rel=1e-6), over


def test_uc_min_up_down_and_start_cost():
    from app.services import uc
    # 6 MW 只能单台（两台最小负荷合计 8.4 MW），20 MW 必须两台 → 第二台必须跟着负荷启停
    D = np.array([6, 20, 20, 6, 6, 20, 20, 6, 6, 20.0])
    two = {"min_up": 2, "min_down": 2}
    units = _uc_units("HS02", len(D), B1=two, B2={**two, "init_on": False})[:2]
    plan = uc.solve(units, D, gap=1e-9)
    assert plan["ok"] and not uc.check(units, plan, D)
    assert list(plan["on"].sum(axis=0)) == [1, 2, 2, 1, 1, 2, 2, 1, 1, 2]
    for u in units:
        u.min_up = 3                                                         # 每段运行 ≥ 3h：两台轮换承担第二台
    p3 = uc.solve(units, D, gap=1e-9)
    assert p3["ok"] and not uc.check(units, p3, D)
    for row in p3["on"]:
        runs = "".join(map(str, row)).split("0")
        assert all(len(x) >= 3 for x in runs[1:-1] if x)                    # 中间完整的运行段都 ≥ 3h
    assert p3["objective"] >= plan["objective"] - 1e-6                      # 约束更紧，成本不会更低
    units[0].min_down = units[1].min_down = 3
    units[0].min_up = units[1].min_up = 3
    assert not uc.solve(units, D)["ok"]                                     # 再加最短停机 3h：无可行解
    # 10 MW 一台、两台都行；16 MW 必须两台。启动成本为 0 时低负荷停一台省气，启动成本很高时一直两台运行
    D = np.array([10, 10, 16, 10, 10, 10, 16, 10.0])
    cheap = _uc_units("HS02", len(D), B1={"start_cost": 0.0, "min_up": 1, "min_down": 1},
                      B2={"start_cost": 0.0, "min_up": 1, "min_down": 1})[:2]
    dear = _uc_units("HS02", len(D), B1={"start_cost": 1e6}, B2={"start_cost": 1e6})[:2]
    pc, pd = uc.solve(cheap, D, gap=1e-9), uc.solve(dear, D, gap=1e-9)
    assert pc["on"].sum() < pd["on"].sum() == 2 * len(D)
    assert uc.evaluate(dear, pd)["starts"].sum() == 0 and uc.evaluate(cheap, pc)["starts"].sum() > 0
    # 当前状态没满足最短停机时间 → 开头几小时必须保持停机
    held = _uc_units("HS02", 4, B1={"init_on": False, "init_h": 1, "min_down": 3})[:2]
    p = uc.solve(held, np.array([20.0, 20, 20, 20]))
    assert not p["ok"]                                                       # 20 MW 需要两台，B1 前 2h 不能启动
    p = uc.solve(held, np.array([12.0, 12, 20, 20]))
    assert p["ok"] and list(p["on"][0]) == [0, 0, 1, 1]


def test_heatpump_cop_model(tmp_path, monkeypatch):
    from app import plant
    cfg = plant.load_config()
    ts = np.array([55.0, 65, 75, 85])
    c = plant.cop_full(ts, 12.0, cfg)
    assert np.all(np.diff(c) < 0)                                           # 供水越热 COP 越低
    assert plant.cop_full(70, 16.0, cfg) > plant.cop_full(70, 10.0, cfg)    # 污水越热 COP 越高
    assert np.all(c <= plant.carnot_cop(ts, 12.0, cfg))                    # 不超过卡诺上限
    assert plant.source_temp(-30, cfg) == cfg["heatpump_model"]["source_temp"]["min_c"]
    assert plant.plf(1.0, cfg) == 1.0 and plant.hp_cop(70, -5, 0.3, cfg) < plant.hp_cop(70, -5, 0.75, cfg)
    # 锅炉效率曲线与仿真器原公式 η = 0.93 − 0.06|r − 0.75| 一致
    r = np.linspace(0.3, 1.0, 15)
    assert np.allclose(plant.boiler_eff(r, cfg), 0.93 - 0.06 * np.abs(r - 0.75))
    src = plant.CONFIG_PATH.read_text(encoding="utf-8")
    bad = tmp_path / "bad.toml"
    bad.write_text(src.replace("eta_carnot = 0.55", "eta_carnot = 1.2"), encoding="utf-8")
    with pytest.raises(plant.PlantConfigError, match="eta_carnot"):
        plant.load_config(bad)
    alt = tmp_path / "alt.toml"
    alt.write_text(src.replace("eta_carnot = 0.55", "eta_carnot = 0.45"), encoding="utf-8")
    monkeypatch.setenv("HEATNET_DISPATCH_CONFIG", str(alt))
    assert plant.load_config()["heatpump_model"]["eta_carnot"] == 0.45


def test_heatpump_station_commitment():
    from app.config import SOURCE_BY_ID
    from app.services import uc
    from app.sim.history import elec_price
    T = 24
    hours = (np.arange(T) + 14) % 24
    labels = [f"12-14 {h:02d}:00" for h in hours]
    tout = 6 + 3 * np.sin((hours - 9) / 24 * 2 * np.pi)
    ts1 = 55 + 0.8 * (10 - tout)
    D = 2.5 + np.cos((hours - 5) / 24 * 2 * np.pi)                          # 低负荷：峰电时段停热泵、靠蓄热
    price = elec_price(hours)
    r = uc.run_station(SOURCE_BY_ID["HS03"], D, tout, ts1, labels, price, {}, 40.0)
    assert r["model"] == "uc_heatpump" and r["cost"]["saving_yuan"] >= -1
    sch = r["schedule"]
    peak_off = [x["hp_on"] for x, p in zip(sch, price) if p == price.max()]
    valley_on = [x["hp_on"] for x, p in zip(sch, price) if p == price.min()]
    assert min(peak_off) == 0 and min(valley_on) == 2
    for x in sch:
        assert x["hp_mw"] + x["eb_mw"] + x["discharge_mw"] - x["charge_mw"] == pytest.approx(x["demand_mw"], abs=0.05)
        for k in ("HP1", "HP2"):
            assert x[f"{k}_on"] == 0 or x[f"{k}_q"] >= 0.3 * 2.5 - 0.01   # 只在运行时受最小负荷约束
    for u in r["units"]:
        if u["commit"]:
            on = [x[f"{u['id']}_on"] for x in sch]
            assert not uc.check_commitment(on, u["init_on"], 24, u["min_up_h"], u["min_down_h"])
    assert r["cost"]["end_soc_pct"]["plan"] >= 40 - 0.1
    assert any("COP" in f for f in r["findings"]) and r["assumptions"]


def test_chp_commitment():
    from app.services import chp
    cfg = chp.load_config()
    T = 24
    labels = [f"12-14 {h:02d}:00" for h in range(T)]
    D = 12 + 4 * np.cos((np.arange(T) - 5) / 24 * 2 * np.pi)               # 负荷很低：背压机组停机由尖峰锅炉补
    r = chp.run(cfg, D, labels, "测试")
    g2 = next(u for u in r["units"] if u["id"] == "G2")
    assert g2["run_hours_opt"] < T and r["cost"]["optimized"]["start_yuan"] >= 12000     # 期末仍停机计再启动
    for row in r["schedule"]:
        assert row["G2_on"] == 1 or (row["G2_q"] == 0 and row["G2_p"] == 0)
    D2 = 31 + 4 * np.cos((np.arange(T) - 5) / 24 * 2 * np.pi)               # 正常负荷：连续运行
    assert all(u["run_hours_opt"] == T for u in chp.run(cfg, D2, labels, "测试")["units"])
    # 停机后必须满足最短停机时间：低价 6h 后高价，最短停机 8h 时不能中途再启动
    for u in cfg["units"]:
        u["commitment"] = {**u["commitment"], "start_cost_yuan": 0, "min_down_h": 8}
    price = np.r_[np.full(6, 0.0), np.full(18, 3.0)]
    plan = chp.optimize_plan(cfg, np.full(T, 12.0), price)
    assert plan["ok"] and not chp.check_feasible(cfg, plan, np.full(T, 12.0))
    for i in range(2):
        off = np.where(plan["on"][i] == 0)[0]
        if len(off):
            assert len(off) >= 8 or off.max() == T - 1


# ---------------------------------------------------------------- 热电协同（optimize_power_heat）
def _chp_hour(cfg, D, price, allow_off=True):
    """单小时穷举：枚举两台机组启停、供热分配与各自发电功率（不足部分由尖峰锅炉补），求“燃料 − 售电 + 启动成本”最小值。
    初始状态为运行且已满足最短运行时间；单小时内停机即“期末停机”，计一次再启动成本。"""
    from app.services import chp
    g1, g2 = cfg["units"]
    pk = chp._peak_cost_per_mwh(cfg)
    pcap = cfg["peak_heater"]["capacity_mw"]
    coal_price = cfg["prices"]["coal_yuan_per_t"]
    sc = [(u.get("commitment") or {}).get("start_cost_yuan", 0) for u in (g1, g2)]
    restart = {(a, b): (1 - a) * sc[0] + (1 - b) * sc[1] for a in (0, 1) for b in (0, 1)}   # 期末停机计再启动
    best = float("inf")
    for on1, on2 in [(1, 1)] + ([(1, 0), (0, 1), (0, 0)] if allow_off else []):
        for q2 in (np.linspace(*chp.q_range(g2), 131) if on2 else [0.0]):
            q1 = min(D - q2, chp.q_range(g1)[1]) if on1 else 0.0
            if on1 and q1 < chp.q_range(g1)[0] - 1e-9:
                continue
            peak = D - q1 - q2
            if peak < -1e-9 or peak > pcap + 1e-9:
                continue
            iv1 = chp.p_interval_at(g1, q1) if on1 else (0.0, 0.0)
            iv2 = chp.p_interval_at(g2, q2) if on2 else (0.0, 0.0)
            if iv1 is None or iv2 is None:
                continue
            for p1 in np.linspace(*iv1, 201):
                for p2 in np.linspace(*iv2, 3):
                    cost = (float(chp.coal(g1, p1, q1) * on1 + chp.coal(g2, p2, q2) * on2) * coal_price
                            + peak * pk - 1000 * price * (p1 + p2) + restart[(on1, on2)])
                    best = min(best, cost)
    return best


def test_power_heat_lp_matches_brute_force():
    from app.services import chp
    cfg = chp.load_config()
    for D, price in [(30.0, 0.19), (30.0, 0.57), (45.0, 0.38), (20.0, 0.19), (12.0, 0.19)]:
        opt = chp.optimize_plan(cfg, np.array([D]), np.array([price]))
        assert opt["ok"] and not chp.check_feasible(cfg, opt, np.array([D]))
        true = chp.evaluate(cfg, opt, np.array([price]))["net_cost_yuan"]
        brute = _chp_hour(cfg, D, price)
        assert true <= brute + 5, (D, price, true, brute)          # MILP 不劣于穷举（穷举网格有离散误差）
        assert true >= brute - 60, (D, price, true, brute)         # 也不会“好得不可能”
    # 不允许停机时与“两台都运行”的穷举一致
    for u in cfg["units"]:
        u["commitment"] = {**u["commitment"], "allow_off": False}
    for D, price in [(30.0, 0.19), (20.0, 0.19)]:
        opt = chp.optimize_plan(cfg, np.array([D]), np.array([price]))
        assert opt["on"].all()
        true = chp.evaluate(cfg, opt, np.array([price]))["net_cost_yuan"]
        assert _chp_hour(cfg, D, price, allow_off=False) - 60 <= true <= _chp_hour(cfg, D, price, allow_off=False) + 5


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
        assert x["net_cost_yuan"] == pytest.approx(x["coal_yuan"] + x["gas_yuan"] + x["start_yuan"] - x["revenue_yuan"], abs=2)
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
