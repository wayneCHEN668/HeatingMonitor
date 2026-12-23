"""二网平衡：调节算法、仿真管网、观察→调节→稳态全过程、稳态记录套用、接口权限。"""
import pytest
from fastapi.testclient import TestClient

from app.services.balance_algo import Settings, check_reading, decide, pick_worst, statistics, validate
from app.sim.secondary import StationNetwork


# ---------------------------------------------------------------- 算法
def test_statistics_and_worst():
    mean, std, max_dev, dev = statistics({"a": 36.0, "b": 40.0, "c": 44.0})
    assert mean == 40.0 and max_dev == 4.0 and dev == {"a": -4.0, "b": 0.0, "c": 4.0}
    assert std == pytest.approx((32 / 3) ** 0.5)
    assert pick_worst({"a": 36.0, "b": 40.0}) == "a"
    assert pick_worst({"a": 36.0, "b": 36.02}, {"a": 0.9, "b": 0.5}) == "b"      # 并列取流量更紧张者
    assert statistics({}) == (None, None, None, {})


def test_decide_direction_deadband_and_limits():
    cfg = Settings()
    down, kind, _ = decide(2.0, None, 100.0, cfg)
    assert kind == "close" and down == 100.0 - cfg.max_step_pct                 # 高于均值关小，限幅
    up, kind, _ = decide(-1.0, None, 60.0, cfg)
    assert kind == "open" and up > 60.0                                          # 低于均值开大
    assert decide(0.4, None, 70.0, cfg)[1] == "hold"                             # 死区
    assert decide(9.0, None, cfg.min_open_pct, cfg)[0] == cfg.min_open_pct       # 不低于最小开度
    assert decide(-3.0, None, 100.0, cfg) == (100.0, "hold", "回温低于目标 3.00℃，已全开")


def test_decide_damps_when_converging():
    cfg = Settings()
    free = decide(2.0, None, 50.0, cfg)[0]
    damped = decide(2.0, 2.8, 50.0, cfg)[0]                                      # 正在收敛：动作减小
    assert free < damped < 50.0
    assert decide(1.0, 3.0, 50.0, cfg)[1] == "hold"                              # 收敛很快：等待响应
    assert decide(2.0, 1.0, 50.0, cfg)[0] == free                                # 发散时不放大


def test_reading_checks_and_settings_validation():
    assert check_reading(True, 50, 40, 10, 10) == ""
    assert "离线" in check_reading(False, None, None, None, 10)
    assert "堵塞" in check_reading(True, 50, 40, 1.0, 10)
    assert "回温" in check_reading(True, 50, 49.8, 10, 10)
    assert validate({"interval_min": "45", "mode": "advisory"}) == {"interval_min": 45, "mode": "advisory"}
    for bad in ({"interval_min": 5}, {"interval_min": 90}, {"observe_h": 0.5}, {"mode": "x"}, {"nope": 1},
                {"std_target_c": float("nan")}):
        with pytest.raises(ValueError):
            validate(bad)


# ---------------------------------------------------------------- 仿真管网
def test_network_hydraulics():
    units = [{"unit_id": f"ST99-B{b}-U{u}", "building_id": f"ST99-B{b}", "area_m2": 1000.0}
             for b in range(1, 5) for u in (1, 2)]
    net = StationNetwork("ST99", units, ref_flow_tph=200, ref_ts2=50, ref_tr2=40, ref_tout=-5, ref_pump_freq=40)
    total = net.hydraulics(40)
    assert total == pytest.approx(sum(u.flow for u in net.units.values()))
    flows = {k: u.flow for k, u in net.units.items()}
    net.units["ST99-B1-U1"].valve = 30
    throttled = net.hydraulics(40)
    assert throttled < total and net.units["ST99-B1-U1"].flow < flows["ST99-B1-U1"]
    assert all(net.units[k].flow > flows[k] for k in flows if k != "ST99-B1-U1")   # 关一个，其他单元分到更多
    assert net.hydraulics(50) > throttled                                          # 提泵速增流量


# ---------------------------------------------------------------- 全过程（接口）
@pytest.fixture(scope="module")
def client():
    from app.main import app
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def chief(client):
    return login(client, "chief", "chief123")


def login(client, user, password):
    r = client.post("/api/auth/login", json={"username": user, "password": password})
    return {"Authorization": f"Bearer {r.json()['data']['token']}"}


def post(client, headers, path, body=None, code=200):
    r = client.post(f"/api/balance/{path}", json=body or {}, headers=headers)
    assert r.status_code == code, r.text
    return r.json()


def get(client, headers, path):
    r = client.get(f"/api/balance/{path}", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["data"]


def run_until(client, headers, sid, statuses, limit=80):
    for _ in range(limit):
        state = post(client, headers, f"{sid}/advance")["data"]
        if state["status"] in statuses:
            return state
    raise AssertionError(f"{sid} 未到达 {statuses}，当前 {state['status']} std={state['summary']['std_c']}")


def test_full_process_converges_and_records(client, chief):
    ov = get(client, chief, "overview")
    assert ov["supported"] and len(ov["stations"]) == 13 and ov["stations"][0]["status"] == "idle"

    state = post(client, chief, "ST02/start", {"speed": 0})["data"]
    assert state["status"] == "observing"
    assert all(u["valve_pct"] == 100 for u in state["units"])
    full_flow = state["run"]["open_flow_tph"]
    state = post(client, chief, "ST02/advance", {"minutes": 60})["data"]
    assert state["status"] == "observing" and all(u["valve_pct"] == 100 for u in state["units"])   # 观察期不调节
    assert state["run"]["cycle_no"] == 0

    state = post(client, chief, "ST02/advance")["data"]                     # 观察期满
    assert state["status"] == "adjusting" and state["run"]["cycle_no"] == 1
    initial = state["run"]["initial_std_c"]
    assert initial > 1.5
    worst = state["run"]["worst_unit_id"]
    bad = {u["unit_id"]: u for u in state["units"] if u["quality"]}
    assert "ST02-B03-U2" in bad and worst not in bad                        # 堵塞单元不能当最不利点
    usable = [u for u in state["units"] if not u["quality"]]
    assert worst == min(usable, key=lambda u: u["tr_c"] - u["offset_c"])["unit_id"]

    state = run_until(client, chief, "ST02", ("stable",))
    assert state["summary"]["std_c"] <= 1.5 < initial
    units = {u["unit_id"]: u for u in state["units"]}
    assert units[worst]["valve_pct"] == 100 and units["ST02-B03-U2"]["valve_pct"] == 100
    assert min(u["valve_pct"] for u in state["units"]) >= state["settings"]["min_open_pct"]
    assert state["summary"]["total_flow_tph"] < full_flow

    snaps = get(client, chief, "ST02/snapshots")
    assert len(snaps) == 1 and len(snaps[0]["units"]) == len(units) and snaps[0]["std_c"] <= 1.5
    hist = get(client, chief, "ST02/history")
    assert hist["t"][0] == 0 and len(hist["units"]) == len(units)
    assert len(hist["cycles"]) == state["run"]["cycle_no"] and hist["cycles"][-1]["actions"]
    assert all(abs(a["valve_to"] - a["valve_from"]) <= state["settings"]["max_step_pct"] + 0.05
               for c in hist["cycles"] for a in c["actions"].values() if a["action"] in ("open", "close"))
    assert get(client, chief, "ST02/actions")
    log = client.get("/api/audit?limit=200", headers=chief).json()["data"]
    assert {"balance_start", "balance_adjust"} <= {r["action"] for r in (log["items"] if isinstance(log, dict) else log)}

    post(client, chief, "ST02/stop", {"restore_full": True})
    state = get(client, chief, "ST02")
    assert state["status"] == "idle" and all(u["valve_pct"] == 100 for u in state["units"])

    # 流量相近：从稳态记录启动，跳过观察期，很快回到稳态
    assert snaps[0]["snapshot_id"]
    again = get(client, chief, "ST02/snapshots")[0]
    assert again["similarity"]["ref_kind"] == "全开流量" and again["similarity"]["similar"]
    state = post(client, chief, f"ST02/snapshots/{again['snapshot_id']}/apply", {"speed": 0})["data"]
    assert state["status"] == "adjusting" and state["summary"]["std_c"] is not None
    saved = {u["unit_id"]: u["valve_pct"] for u in again["units"]}
    assert {u["unit_id"]: u["valve_pct"] for u in state["units"]} == saved
    state = run_until(client, chief, "ST02", ("stable",), limit=12)
    assert state["summary"]["std_c"] <= 1.5
    assert len(get(client, chief, "ST02/runs")) == 2
    post(client, chief, "ST02/stop", {"restore_full": True})


def test_participation_offset_and_manual_valve(client, chief):
    sid, skipped, warm = "ST10", "ST10-B01-U1", "ST10-B02-U1"    # 不用 ST12：它注入了间歇通讯故障
    patch = lambda uid, body, code=200: client.patch(f"/api/balance/{sid}/units/{uid}", json=body, headers=chief).status_code == code
    assert patch(skipped, {"participate": False, "valve_pct": 70})
    assert patch(warm, {"offset_c": 2.0})
    assert patch(warm, {"offset_c": 9}, 400) and patch(warm, {"valve_pct": 50}, 400)
    state = post(client, chief, f"{sid}/start", {"speed": 0})["data"]
    units = {u["unit_id"]: u for u in state["units"]}
    assert units[skipped]["valve_pct"] == 70                                  # 不参与单元不被全开
    state = run_until(client, chief, sid, ("stable",))
    units = {u["unit_id"]: u for u in state["units"]}
    assert units[skipped]["valve_pct"] == 70 and units[skipped]["dev_c"] is None
    mean = state["summary"]["mean_c"]
    assert units[warm]["target_c"] == pytest.approx(mean + 2.0, abs=0.02)
    w = units[warm]
    if not w["is_worst"] and w["valve_pct"] < 99.5:                           # 按偏移后的目标控制，误差在目标范围内
        assert abs(w["tr_c"] - (mean + 2.0)) <= state["settings"]["std_target_c"] + 0.05
    assert post(client, chief, f"{sid}/worst", {"unit_id": skipped}, code=400)
    post(client, chief, f"{sid}/stop", {"restore_full": True})
    assert {u["unit_id"]: u for u in get(client, chief, sid)["units"]}[skipped]["valve_pct"] == 70


def test_stable_requires_every_adjustable_unit_near_target(client, chief):
    """短间隔下步长小，只看标准差和阀位变化会过早判稳。"""
    sid = "ST05"
    assert client.patch(f"/api/balance/{sid}/settings", json={"interval_min": 10}, headers=chief).status_code == 200
    post(client, chief, f"{sid}/start", {"speed": 0})
    state = run_until(client, chief, sid, ("stable",), limit=250)
    lo, target = state["settings"]["min_open_pct"], state["settings"]["std_target_c"]
    for u in state["units"]:
        d = u["dev_c"]
        if d is None or u["is_worst"] or (d < 0 and u["valve_pct"] >= 99.5) or (d > 0 and u["valve_pct"] <= lo + 0.5):
            continue
        assert abs(d) <= target + 0.05, u
    post(client, chief, f"{sid}/stop", {"restore_full": True})


def test_changing_offset_in_steady_state_moves_the_valve(client, chief):
    sid = "ST01"
    post(client, chief, f"{sid}/start", {"speed": 0})
    state = run_until(client, chief, sid, ("stable",))
    unit = next(u for u in state["units"] if not u["is_worst"] and not u["quality"] and 40 < u["valve_pct"] < 85)
    patch = lambda body: client.patch(f"/api/balance/{sid}/units/{unit['unit_id']}", json=body, headers=chief).json()["data"]
    assert patch({"offset_c": 0})["status"] == "stable"                       # 值没变：保持稳态
    assert patch({"offset_c": 2.0})["status"] == "adjusting"
    state = post(client, chief, f"{sid}/advance")["data"]
    after = {u["unit_id"]: u for u in state["units"]}[unit["unit_id"]]
    assert after["valve_pct"] > unit["valve_pct"]                             # 目标回温提高 → 开大
    run_until(client, chief, sid, ("stable",))
    post(client, chief, f"{sid}/stop", {"restore_full": True})
    assert client.patch(f"/api/balance/{sid}/units/{unit['unit_id']}", json={"offset_c": 0}, headers=chief).status_code == 200


def test_advisory_mode_waits_for_confirmation(client, chief):
    sid = "ST13"
    r = client.patch(f"/api/balance/{sid}/settings", json={"mode": "advisory", "observe_h": 1}, headers=chief)
    assert r.status_code == 200
    post(client, chief, f"{sid}/start", {"speed": 0})
    state = post(client, chief, f"{sid}/advance")["data"]
    assert state["pending"] and all(u["valve_pct"] == 100 for u in state["units"])    # 未确认不下发
    n = state["run"]["pending_cycle"]
    state = post(client, chief, f"{sid}/cycles/{n}/confirm", {"apply": True})["data"]
    assert not state["pending"] and any(u["valve_pct"] < 100 for u in state["units"])
    post(client, chief, f"{sid}/cycles/{n}/confirm", {"apply": True}, code=400)      # 不能重复下发
    state = post(client, chief, f"{sid}/advance")["data"]
    before = {u["unit_id"]: u["valve_pct"] for u in state["units"]}
    state = post(client, chief, f"{sid}/cycles/{state['run']['pending_cycle']}/confirm", {"apply": False})["data"]
    assert {u["unit_id"]: u["valve_pct"] for u in state["units"]} == before
    post(client, chief, f"{sid}/stop", {"restore_full": True})


def test_interlocks_pause_and_resume(client, chief):
    from app.main import S
    sid = "ST06"
    post(client, chief, f"{sid}/start", {"speed": 0})
    post(client, chief, f"{sid}/advance")
    valves = {u["unit_id"]: u["valve_pct"] for u in get(client, chief, sid)["units"]}
    conditions = S.balance.bus.conditions                   # 后台线程每 2 秒刷新实时快照，所以替换取工况的函数
    S.balance.bus.conditions = lambda s: {**conditions(s), "online": False}
    try:
        state = post(client, chief, f"{sid}/advance")["data"]
        assert state["status"] == "paused" and "通讯中断" in state["run"]["pause_reason"]
        assert {u["unit_id"]: u["valve_pct"] for u in state["units"]} == valves        # 阀位保持
        post(client, chief, f"{sid}/resume", code=400)
    finally:
        S.balance.bus.conditions = conditions
    assert post(client, chief, f"{sid}/resume")["data"]["status"] == "adjusting"
    assert post(client, chief, f"{sid}/pause")["data"]["status"] == "paused"
    post(client, chief, f"{sid}/advance", code=400)
    post(client, chief, f"{sid}/stop")


def test_permissions_and_flow_mismatch(client, chief):
    manager = login(client, "manager", "mgr123")
    assert get(client, manager, "ST01")["status"] == "idle"
    post(client, manager, "ST01/start", code=403)
    master = login(client, "zhao", "zhao123")
    visible = {s["station_id"] for s in get(client, master, "overview")["stations"]}
    assert visible and len(visible) < 13
    hidden = next(s for s in ("ST01", "ST02", "ST05", "ST08", "ST11") if s not in visible)
    assert client.get(f"/api/balance/{hidden}", headers=master).status_code == 403
    token = client.post("/api/auth/agent-tokens", json={"profile": "dispatch", "agent": "t"}, headers=chief).json()
    agent = {"Authorization": f"Bearer {token['data']['token']}"}
    post(client, agent, "ST01/start", code=403)
    assert client.get("/api/balance/ST99", headers=chief).status_code == 404
    post(client, chief, "ST01/pause", code=400)

    from app.main import S
    snap = get(client, chief, "ST02/snapshots")[0]
    station = S.balance.bus.net("ST02")
    ref = station.ref_pump_freq
    station.ref_pump_freq = ref * 1.3                                           # 相当于水力工况明显改变
    try:
        r = post(client, chief, f"ST02/snapshots/{snap['snapshot_id']}/apply", code=400)
        assert r["error"]["code"] == "FLOW_MISMATCH"
        post(client, chief, f"ST02/snapshots/{snap['snapshot_id']}/apply", {"force": True, "speed": 0})
        post(client, chief, "ST02/stop")
    finally:
        station.ref_pump_freq = ref


def test_running_process_survives_restart(client, chief):
    from app.main import S
    from app.services.balance import BalanceService
    post(client, chief, "ST09/start", {"speed": 0})
    post(client, chief, "ST09/advance")
    old = S.balance.state("ST09")
    revived = BalanceService(S.engine, S.ops.md, S.db)
    new = revived.state("ST09")
    assert new["status"] == old["status"] and new["run"]["run_id"] == old["run"]["run_id"]
    assert new["run"]["worst_unit_id"] == old["run"]["worst_unit_id"]
    assert [u["valve_pct"] for u in new["units"]] == [u["valve_pct"] for u in old["units"]]
    revived.advance("ST09")
    assert revived.state("ST09")["run"]["cycle_no"] == old["run"]["cycle_no"] + 1
    scada = BalanceService(S.engine, S.ops.md, S.db, simulated=False)
    assert scada.overview(["ST09"]) == []
    with pytest.raises(ValueError, match="尚未实现"):
        scada.state("ST09")
    post(client, chief, "ST09/stop", {"restore_full": True})
