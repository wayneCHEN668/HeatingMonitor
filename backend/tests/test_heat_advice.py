"""按小时预报的二次供温建议：辨识、无反馈估计、联合优化、接口与权限、MCP、回测。"""
import asyncio

import numpy as np
import pytest
from fastapi.testclient import TestClient
from mcp import Client

from app.main import S, app
from app.services.heat_advice import (AdviceError, Station, estimate_openloop, ewma, fit_feedback, lam_of,
                                      load_config, optimize)
from mcp_server import HeatnetAPI, build_server


def H(tok):
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture(scope="module")
def tc():
    with TestClient(app) as c:
        def login(u, pw):
            return H(c.post("/api/auth/login", json={"username": u, "password": pw}).json()["data"]["token"])
        c.s = {u: login(u, pw) for u, pw in [("dispatcher", "disp123"), ("zhao", "zhao123"), ("service", "svc123")]}
        c.agent = c.post("/api/auth/agent-tokens", headers=c.s["dispatcher"],
                         json={"agent": "供温建议测试", "profile": "dispatch"}).json()["data"]["token"]
        yield c


def advice(tc, who="dispatcher", **params):
    r = tc.get("/api/ai/ts2-advice", headers=tc.s[who], params=params)
    assert r.status_code == 200, r.text
    return r.json()


def station(floor=19.0, alpha=0.56, mode="feedback", tin0=None, sigma_alpha=0.0, sid="ST01"):
    return Station(sid, mode, alpha, 4.0, 0.4, 100.0, 0.0, floor if tin0 is None else tin0, 0.15, sigma_alpha, floor)


# ---------------------------------------------------------------- 辨识
def test_fit_recovers_alpha_from_noisy_room_temp():
    cfg = load_config()
    rng = np.random.default_rng(0)
    n = 720
    tout = -10 + 6 * np.sin(np.arange(n) * 2 * np.pi / 24) + rng.normal(0, 1, n).cumsum() * 0.1
    tm = 40 - 0.8 * tout + rng.normal(0, 0.3, n)
    lam = lam_of(4)
    tin = ewma(tout, lam) + 0.57 * ewma(tm - tout, lam) + rng.normal(0, 0.12, n)
    f = fit_feedback(tout, tm, tin, 4.0, cfg)
    assert f["alpha"] == pytest.approx(0.57, abs=0.003)
    assert f["rmse"] == pytest.approx(0.12, abs=0.02) and abs(f["bias"]) < 0.1


def test_openloop_estimate_is_weighted_and_needs_peers():
    cfg = load_config()
    peers = [{"alpha": a, "K": 57.0, "k1_design": 100 * 57 / (1 - a) / 57} for a in (0.55, 0.57, 0.59)]
    est = estimate_openloop(57.0, 57.0 / (1 - 0.50) / 1.0, peers, cfg)
    lo, hi = sorted((est["alpha_peer"], est["alpha_meter"]))
    assert lo <= est["alpha"] <= hi and est["sigma_alpha"] >= 0.015
    with pytest.raises(AdviceError) as e:
        estimate_openloop(57.0, 100.0, [], cfg)
    assert e.value.code == "NO_PEERS"


def test_openloop_never_raises_only_because_of_uncertainty():
    """无反馈：现行曲线下预计 20℃（高于住户下限 19℃ 但低于下限+裕度）时，要求 = 维持现状，而不是升温。"""
    cfg = load_config()
    st = station(mode="openloop", tin0=20.0, sigma_alpha=0.05)
    tout = np.full(24, -10.0)
    tm_cur = np.full(24, -10 + 30 / st.alpha)          # 稳态室温 20℃
    req, sigma = st.requirement(tout, cfg, tm_cur)
    assert st.floor + cfg["confidence"]["z_openloop"] * sigma[0] > 20.0
    assert np.allclose(req, 20.0, atol=1e-6)


# ---------------------------------------------------------------- 优化
def test_optimize_holds_room_at_floor_and_respects_preheat_cap_and_capacity():
    cfg = load_config()
    H_ = 36
    tout = np.r_[np.full(12, -6.0), np.full(12, -18.0), np.full(12, -6.0)]
    st = station(floor=19.5)
    req = [np.full(H_, 19.5)]
    lo, hi = [np.full(H_, 25.0)], [np.full(H_, 75.0)]
    prev = [float(st.ts2_of(-6 + 25.5 / st.alpha, -6.0))]
    free = optimize([st], tout, req, lo, hi, prev, cfg)["stations"][0]
    assert free["tin"].min() >= 19.45 and free["tin"][:6] == pytest.approx([19.5] * 6, abs=0.05)
    q_free = st.k1 * (free["tm"] - free["tin"])
    limit = q_free.max() * 0.93
    sol = optimize([st], tout, req, lo, hi, prev, cfg, limit_kw=limit)
    tight = sol["stations"][0]
    q = st.k1 * (tight["tm"] - tight["tin"])
    assert q.max() <= limit + 1e-3 and sol["over_limit_kw"].max() < 1e-3
    assert tight["tin"][8:20].max() > 20.0                              # 寒潮前/中利用蓄热
    assert tight["tin"].max() <= cfg["comfort"]["preheat_max_room_c"] + 1e-6


# ---------------------------------------------------------------- 接口
def test_advice_both_cases(tc):
    r = advice(tc)
    d = r["data"]
    cfg = load_config()
    by = {s["station_id"]: s for s in d["stations"]}
    assert len(by) == 13 and d["totals"]["openloop"] == len(cfg["sensors"]["no_room_sensor"]) == 4
    assert by["ST03"]["mode"] == "openloop" and by["ST01"]["mode"] == "feedback"
    assert by["ST02"]["shift_next6h_c"] < -2 and by["ST02"]["saving_pct"] > 3       # 过热站下调
    assert by["ST10"]["shift_next6h_c"] > 2                                          # 偏冷站上调（有投诉）
    assert any("不热" in n for n in by["ST10"]["notes"])
    assert len(by["ST01"]["hourly"]) == 24 and r["evidence"]
    for s in d["stations"]:
        lo, hi = (25, 50) if s["system"] == "floor" else (28, 75)
        assert all(lo - 1e-6 <= h["ts2"] <= hi + 1e-6 for h in s["hourly"])
        assert all(abs(a[1] - b[1]) <= 8 + 1e-6 for a, b in zip(s["current_curve"], s["suggested_curve"]))

    o = advice(tc, mode="openloop")["data"]
    assert o["totals"]["feedback"] == 0
    st10 = next(s for s in o["stations"] if s["station_id"] == "ST10")
    assert st10["shift_next6h_c"] >= 0                                               # 无反馈 + 报修：不下调
    one = advice(tc, scope="ST02", horizon=48)["data"]
    assert [s["station_id"] for s in one["stations"]] == ["ST02"] and len(one["ts"]) == 48


def test_advice_validation_and_scope(tc):
    for params, code in [({"horizon": 3}, "BAD_HORIZON"), ({"mode": "x"}, "BAD_MODE")]:
        r = tc.get("/api/ai/ts2-advice", headers=tc.s["dispatcher"], params=params)
        assert r.status_code == 400 and r.json()["error"]["code"] == code
    mine = advice(tc, "zhao")["data"]["stations"]
    assert len(mine) == 4
    other = next(s for s in ("ST01", "ST07", "ST11") if s not in {x["station_id"] for x in mine})
    assert tc.get("/api/ai/ts2-advice", headers=tc.s["zhao"], params={"scope": other}).status_code == 403
    assert tc.get("/api/ai/ts2-advice", headers=tc.s["service"]).status_code == 403


def test_missing_room_data_falls_back_to_openloop(tc):
    df = S.store.stations["ST01"]
    saved = df["tin"].copy()
    try:
        df.loc[df.index[-40:], "tin"] = np.nan
        s = advice(tc, scope="ST01")["data"]["stations"][0]
        assert s["mode"] == "openloop" and "有效比例" in s["sensor_note"]
    finally:
        df["tin"] = saved


def test_mcp_tool(tc):
    async def run():
        async with Client(build_server(HeatnetAPI(client=tc, token=tc.agent))) as c:
            a = await c.call_tool("optimize_supply_temp", {"scope": "ST02"})
            b = await c.call_tool("optimize_supply_temp", {})
            return a.structured_content, b.structured_content

    one, net = asyncio.run(run())
    assert one["ok"] and len(one["data"]["hourly"]) == 24 and one["data"]["stations"][0]["suggested_curve"]
    assert len(net["data"]["stations"]) == 13 and "hourly" not in net["data"]


# ---------------------------------------------------------------- 回测
def test_backtest_saves_heat_without_making_homes_colder(tc):
    r = tc.get("/api/ai/ts2-advice/backtest", headers=tc.s["dispatcher"], params={"days": 7})
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    t = d["totals"]
    assert t["feedback"]["saving_pct"] > 1.5 and t["configured"]["saving_pct"] > 1
    assert t["feedback"]["household_cold_pct"] <= 5 and t["configured"]["household_cold_pct"] <= t["current"]["household_cold_pct"]
    assert t["openloop"]["saving_pct"] >= -0.2
    assert t["openloop"]["household_cold_pct"] <= t["current"]["household_cold_pct"] + 0.3
    assert t["feedback"]["saving_pct"] <= d["ideal_saving_pct"] + 0.5
    st10 = next(x for x in d["stations"] if x["station_id"] == "ST10")
    assert st10["feedback"]["household_cold_pct"] < st10["current"]["household_cold_pct"] - 50
    assert len(d["loo"]) == 9
    r = tc.get("/api/ai/ts2-advice/backtest", headers=tc.s["dispatcher"], params={"days": 60})
    assert r.status_code == 400 and r.json()["error"]["code"] == "BAD_DAYS"
