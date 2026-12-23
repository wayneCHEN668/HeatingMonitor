"""室温抽样修正偏移：估计与换算公式、仿真里的实际效果、接口校验与权限。"""
import random
import statistics as st

import pytest
from fastapi.testclient import TestClient

from app.services.balance_room_algo import (DEFAULT_SIGMA_W, lmtd, offsets_for, pooled_sigma, signature, summarize,
                                            target_return)


# ---------------------------------------------------------------- 公式
def test_signature_roundtrip():
    r = signature(52, 39, 19, -11)
    assert r == pytest.approx(30 / lmtd(52, 39, 19))
    assert target_return(r, 52, -11, 19) == pytest.approx(39, abs=1e-3)
    assert target_return(r, 52, -11, 20) > 39                      # 室温要更高 → 回温要更高
    assert signature(52, 39, 40, -11) is None and signature(39, 40, 19, -11) is None


def test_offsets_direction_and_weather_scaling():
    # 三个单元回温相同但室温不同：冷的要给正偏移
    rooms = {"cold": 18.0, "mid": 19.5, "warm": 21.0}
    sigs = {k: signature(52, 39, t, -11) for k, t in rooms.items()}
    off, room, clipped = offsets_for(sigs, {k: 52.0 for k in sigs}, -11, 39.0)
    assert off["cold"] > 0 > off["warm"] and not any(clipped.values())
    assert sum(off.values()) == pytest.approx(0, abs=1e-6) and 18 < room < 21
    assert off["cold"] == pytest.approx((room - 18.0) / 0.36, rel=0.35)    # 每 1℃ 室温约 2.8℃ 回温
    # 同一批热特征，转暖、供温降低后偏移按比例缩小
    warm, _, _ = offsets_for(sigs, {k: 40.0 for k in sigs}, 1, 32.0)
    assert 0 < warm["cold"] < off["cold"]


def test_sigma_and_shrinkage():
    few = {"a": [18.0, 20.0], "b": [21.0, 21.5]}
    assert pooled_sigma(few)[:2] == (DEFAULT_SIGMA_W, "default")   # 自由度不足用默认值
    rng = random.Random(1)
    truth = {f"u{i}": 19 + rng.gauss(0, 1.0) for i in range(60)}
    groups = {k: [t + rng.gauss(0, 1.2) for _ in range(3)] for k, t in truth.items()}
    s = summarize(groups)
    assert s["sigma_w_source"] == "data" and s["sigma_w"] == pytest.approx(1.2, abs=0.2)
    assert s["between_std"] < s["observed_std"]                    # 扣掉抽样噪声
    assert s["ci_low"] <= s["between_std"] <= s["ci_high"]
    rmse = lambda est: (sum((est[k] - truth[k]) ** 2 for k in truth) / len(truth)) ** 0.5
    assert rmse({k: u["est"] for k, u in s["units"].items()}) < rmse({k: u["mean"] for k, u in s["units"].items()})
    one = summarize({k: v[:1] for k, v in groups.items()})
    assert one["lam_mean"] < s["lam_mean"]                         # 样本越少收缩越强


# ---------------------------------------------------------------- 接口与仿真效果
@pytest.fixture(scope="module")
def client():
    from app.main import app
    with TestClient(app) as c:
        yield c


def login(client, user, password):
    r = client.post("/api/auth/login", json={"username": user, "password": password})
    return {"Authorization": f"Bearer {r.json()['data']['token']}"}


@pytest.fixture(scope="module")
def chief(client):
    return login(client, "chief", "chief123")


def call(client, headers, method, path, body=None, code=200):
    r = client.request(method, f"/api/balance/{path}", json=body, headers=headers)
    assert r.status_code == code, r.text
    return r.json()


def balance_until_stable(client, chief, sid):
    for _ in range(80):
        state = call(client, chief, "POST", f"{sid}/advance", {})["data"]
        if state["status"] == "stable":
            return call(client, chief, "POST", f"{sid}/advance", {"minutes": 1440})["data"]
    raise AssertionError(f"{sid} 未到稳态")


def true_room_std(sid):
    from app.main import S
    net = S.balance.bus.net(sid)
    return st.stdev(net.units[k].room for k, u in S.balance.units[sid].items() if u["participate"] and not net.units[k].fault)


def test_correction_reduces_room_spread(client, chief):
    from app.main import S
    sid = "ST01"
    base = S.balance.bus.conditions
    frozen = base(sid)                                             # 固定工况，前后可比
    S.balance.bus.conditions = lambda s: dict(frozen) if s == sid else base(s)
    try:
        call(client, chief, "POST", f"{sid}/start", {"speed": 0})
        balance_until_stable(client, chief, sid)
        before = true_room_std(sid)
        first = call(client, chief, "POST", f"{sid}/room/simulate", {"households": 8})["data"]["survey_id"]
        s = call(client, chief, "GET", f"{sid}/room-suggestion?survey_id={first}")["data"]
        assert s["units"] and not s["warnings"], s["warnings"]
        assert all(abs(u["new_c"] - (u["current_c"] + 0.6 * (u["suggested_c"] - u["current_c"]))) <= 0.101 for u in s["units"])    # 两处取整
        # 房间偏冷的单元建议提高回温
        cold, warm = min(s["units"], key=lambda u: u["room_est_c"]), max(s["units"], key=lambda u: u["room_est_c"])
        assert cold["suggested_c"] > warm["suggested_c"]
        r = call(client, chief, "POST", f"{sid}/room-apply", {"survey_id": first, "fraction": 1.0})["data"]
        assert r["n_changed"] > 0
        assert call(client, chief, "GET", sid)["data"]["status"] == "adjusting"     # 稳态下改偏移会重新调节
        past = call(client, chief, "GET", f"{sid}/history")["data"]
        balance_until_stable(client, chief, sid)
        later = call(client, chief, "GET", f"{sid}/history")["data"]
        kept = dict(zip(later["t"], later["std"]))                  # 长历史会抽稀，按时间点比较
        same = [(v, kept[t]) for t, v in zip(past["t"], past["std"]) if t in kept]
        assert len(same) > 20 and all(a == b for a, b in same)        # 改偏移不能改写此前的历史曲线
        assert any(u["offset"][-1] != 0 for u in later["units"]) and all(u["offset"][0] == 0 for u in later["units"])
        after = true_room_std(sid)
        assert after < 0.75 * before, (before, after)

        second = call(client, chief, "POST", f"{sid}/room/simulate", {"households": 8})["data"]["survey_id"]
        listing = call(client, chief, "GET", f"{sid}/room")["data"]
        assert [x["survey_id"] for x in listing["surveys"]] == [second, first]
        newest = next(x for x in listing["surveys"] if x["survey_id"] == second)
        oldest = next(x for x in listing["surveys"] if x["survey_id"] == first)
        assert newest["stats"]["between_std"] < oldest["stats"]["between_std"]
        assert listing["n_signatures"] > 0
        assert newest["paired"]["n_households"] >= 100              # 同一户配对
        assert newest["paired"]["unit_std_after"] < newest["paired"]["unit_std_before"]
        detail = call(client, chief, "GET", f"{sid}/room/{second}")["data"]
        assert detail["units"] and all(u["n"] == 8 for u in detail["units"])

        # 天气变化：不重新测室温，按热特征换算
        cold_offsets = call(client, chief, "GET", f"{sid}/room-suggestion?fraction=1")["data"]["units"]
        frozen.update(tout=frozen["tout"] + 12, ts2=20 + (frozen["ts2"] - 20) * 0.65, tr2=20 + (frozen["tr2"] - 20) * 0.65)
        call(client, chief, "POST", f"{sid}/advance", {"minutes": 1440})
        warm_s = call(client, chief, "GET", f"{sid}/room-suggestion?fraction=1")["data"]
        spread = lambda rows: st.fmean(abs(u["suggested_c"]) for u in rows)
        assert spread(warm_s["units"]) < 0.85 * spread(cold_offsets)
        assert any("室外温度" in w for w in warm_s["warnings"])

        call(client, chief, "DELETE", f"{sid}/room/{first}")
        call(client, chief, "GET", f"{sid}/room/{first}", code=404)
        call(client, chief, "POST", f"{sid}/stop", {"restore_full": True})
    finally:
        S.balance.bus.conditions = base


def test_stale_worst_point_is_flagged(client, chief):
    """偏移把另一个单元变成最不利点时要提示改选；改选后能重新达到稳态。"""
    from app.main import S
    sid = "ST13"
    base = S.balance.bus.conditions
    frozen = {**base(sid), "online": True}
    S.balance.bus.conditions = lambda s: dict(frozen) if s == sid else base(s)
    try:
        call(client, chief, "POST", f"{sid}/start", {"speed": 0})
        balance_until_stable(client, chief, sid)
        anchor = S.balance.runs[sid]["worst_unit_id"]
        other = next(k for k, u in S.balance.units[sid].items() if k != anchor and u["valve_pct"] < 99)
        assert call(client, chief, "GET", sid)["data"]["suggest_worst"] is None
        S.balance.set_offsets(sid, {other: 5.0, anchor: -3.0}, "test")
        for _ in range(60):                                # 该单元开到头仍追不上时出现提示
            hint = call(client, chief, "POST", f"{sid}/advance", {})["data"]["suggest_worst"]
            if hint:
                break
        assert hint and hint["gap_c"] > 1.5
        call(client, chief, "POST", f"{sid}/worst", {"unit_id": hint["unit_id"]})
        assert call(client, chief, "GET", sid)["data"]["suggest_worst"] is None
        balance_until_stable(client, chief, sid)
    finally:
        S.balance.set_offsets(sid, {k: 0.0 for k in S.balance.units[sid]}, "test")
        call(client, chief, "POST", f"{sid}/stop", {"restore_full": True})
        S.balance.bus.conditions = base


def test_entry_validation_scope_and_permissions(client, chief):
    sid, uid = "ST05", "ST05-B01-U1"
    add = lambda rows, code=200, h=None: call(client, h or chief, "POST", f"{sid}/room", {"readings": rows}, code)
    row = {"unit_id": uid, "household": "101", "room_c": 19.5}
    add([], 400)
    add([row, row], 400)
    add([{**row, "room_c": 80}], 400)
    add([{**row, "unit_id": "ST01-B01-U1"}], 400)
    add([{**row, "household": " "}], 400)
    survey = add([row])["data"]["survey_id"]
    few = [{**row, "unit_id": f"ST05-B0{b}-U1"} for b in (1, 2, 3, 4)]
    add(few)
    add(few)
    assert call(client, chief, "GET", f"{sid}/room")["data"]["surveys"][0]["paired"] is None    # 4 户不够做前后对比
    # 只有一个单元：可以记录，但算不出偏移
    call(client, chief, "GET", f"{sid}/room-suggestion?survey_id={survey}", code=400)
    call(client, chief, "GET", f"{sid}/room-suggestion", code=404)              # 还没有采用过任何批次
    call(client, chief, "GET", f"ST06/room/{survey}", code=404)                  # 不能跨站读取
    many = call(client, chief, "POST", f"{sid}/room/simulate", {"households": 1})["data"]["survey_id"]
    s = call(client, chief, "GET", f"{sid}/room-suggestion?survey_id={many}")["data"]
    assert any("不足 3 户" in w for w in s["warnings"]) and any("未处于稳态" in w for w in s["warnings"])
    call(client, chief, "GET", f"{sid}/room-suggestion?survey_id={many}&fraction=2", code=400)
    call(client, chief, "POST", f"{sid}/room-apply", {"survey_id": many, "unit_ids": ["nope"]}, code=400)
    manager = login(client, "manager", "mgr123")
    assert call(client, manager, "GET", f"{sid}/room")["data"]["surveys"]
    add([row], 403, manager)
    call(client, manager, "POST", f"{sid}/room-apply", {"survey_id": many}, code=403)
    call(client, manager, "DELETE", f"{sid}/room/{many}", code=403)
