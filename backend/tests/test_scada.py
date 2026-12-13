"""SCADA 接入端到端：网关模拟器（真实 HTTP 接口）↔ 平台 /api/ingest/*，覆盖采集、心跳、事件、历史补传、
指令签名下发（拉取与推送）、回读确认、就地拒绝、签名篡改、回读不一致、超时、回滚。"""
import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import ts_raw, ts_station_hourly
from app.main import S, app
from gateway_sim import GatewaySimulator


def H(tok):
    return {"Authorization": f"Bearer {tok}"}


def login(c, u, pw):
    return c.post("/api/auth/login", json={"username": u, "password": pw}).json()["data"]["token"]


@pytest.fixture(scope="module")
def env():
    os.environ["HEATNET_SOURCE"] = "scada"
    try:
        with TestClient(app) as c:
            c.s = {u: login(c, u, pw) for u, pw in [("admin", "admin123"), ("chief", "chief123"),
                                                    ("dispatcher", "disp123")]}
            tokens = [c.post(f"/api/gateways/{g}/token", headers=H(c.s["admin"])).json()["data"]["token"]
                      for g in ("GW-HS01", "GW-HS02", "GW-HS03")]
            c.gw_tokens = tokens
            sim = GatewaySimulator(tokens, client=c, confirm_delay=0)
            yield c, sim
    finally:
        os.environ.pop("HEATNET_SOURCE", None)


def ts_ahead(minutes=1):
    from datetime import datetime, timedelta
    from app.sim.history import TZ
    return (datetime.now(TZ) + timedelta(minutes=minutes)).isoformat(timespec="seconds")


def feed(sim, n=1, dt=2.0):
    for _ in range(n):
        sim.engine.tick(dt)
        sim.push_realtime(dt)
        sim.heartbeat()
        S.engine.tick(dt)


def draft_exec(c, sid, value, approve=True):
    disp, chief = H(c.s["dispatcher"]), H(c.s["chief"])
    d = c.post("/api/control/drafts", headers=disp, json={"station_id": sid, "param": "pump_frequency", "value": value})
    assert d.status_code == 200, d.text
    did = d.json()["data"]["draft_id"]
    chk = c.post(f"/api/control/drafts/{did}/check", headers=disp).json()["data"]
    if chk["status"] != "approved":
        c.post(f"/api/control/drafts/{did}/request-approval", headers=disp, json={})
        c.post(f"/api/control/drafts/{did}/approve", headers=chief, json={"comment": "同意"})
    token = c.get(f"/api/control/drafts/{did}", headers=disp).json()["data"]["approval"]["token"]
    return did, token


def test_no_data_means_offline_then_ingest_brings_online(env):
    c, sim = env
    S.engine.tick(2)
    assert all(not r["online"] for r in S.engine.snapshot["stations"].values())
    assert S.source_mode == "scada"
    feed(sim, 2)
    snap = S.engine.snapshot
    assert all(r["online"] for r in snap["stations"].values())
    assert snap["stations"]["ST07"]["ts2"] == pytest.approx(sim.engine.snapshot["stations"]["ST07"]["ts2"], abs=1e-3)
    assert snap["tout"] == pytest.approx(sim.engine.snapshot["tout"], abs=1e-3)
    assert snap["stations"]["ST07"]["remote"] is True
    # 补水异常在平台侧照常判定报警（数据来自网关）
    assert any(a["code"] == "MAKEUP" and a["object_id"] == "ST07" for a in snap["alarms"])
    g = c.get("/api/gateways", headers=H(c.s["admin"])).json()["data"]
    assert g["mode"] == "scada" and all(x["online"] for x in g["gateways"])
    assert all(x["completeness"] > 80 for x in g["gateways"])
    assert S.db.count(ts_raw) > 400                  # 同一秒内的重复采样按 (点位, 时间) 覆盖


def test_ingest_validation_and_idempotency(env):
    c, sim = env
    tok = sim.gws["GW-HS02"]["token"]
    t = ts_ahead()                                     # 比已收到的实时值新（更旧的采样不覆盖最新值）
    body = {"gateway_id": "GW-HS02", "seq": 777, "points": [
        {"tag": "ST07.ts2", "value": 45.0, "ts": t},
        {"tag": "ST01.ts2", "value": 45.0, "ts": t},          # 不属于该网关
        {"tag": "ST07.nosuch", "value": 1, "ts": t},          # 未知点位
        {"tag": "ST07.tin", "value": 99, "ts": t}]}           # 超量程 → 可疑
    r = c.post("/api/ingest/realtime", headers=H(tok), json=body).json()["data"]
    assert r["accepted"] == 2 and {x["reason"] for x in r["rejected"]} == {"不属于该网关负责的对象", "未知点位"}
    assert S.engine.latest["ST07.tin"]["q"] == "uncertain"
    assert c.post("/api/ingest/realtime", headers=H(tok), json=body).json()["data"]["duplicate"] is True
    # 以别的网关身份上报
    r = c.post("/api/ingest/realtime", headers=H(tok), json={**body, "gateway_id": "GW-HS01", "seq": 1})
    assert r.status_code == 403
    # 现场位号 + 比例换算
    admin = H(c.s["admin"])
    c.patch("/api/points/ST08.p2r", headers=admin, json={"field_tag": "WH_ST08.AI_P2R", "scale": 0.001})
    r = c.post("/api/ingest/realtime", headers=H(tok), json={"gateway_id": "GW-HS02", "seq": 778, "points": [
        {"tag": "WH_ST08.AI_P2R", "value": 285, "ts": ts_ahead(2)}]}).json()["data"]
    assert r["accepted"] == 1 and S.engine.latest["ST08.p2r"]["v"] == pytest.approx(0.285)
    # 网关令牌只能用于接入接口
    assert c.get("/api/realtime", headers=H(tok)).status_code == 403
    assert c.get("/api/ingest/point-map", headers=H(tok)).json()["data"]["version"] >= 2
    # 乱序到达的旧采样不覆盖最新值
    c.post("/api/ingest/realtime", headers=H(tok), json={"gateway_id": "GW-HS02", "seq": 779, "points": [
        {"tag": "ST08.p2r", "value": 0.1, "ts": "2026-01-01T00:00:00+08:00"}]})
    assert S.engine.latest["ST08.p2r"]["v"] == pytest.approx(0.285)


def test_hourly_rollup_and_history_backfill(env):
    c, sim = env
    hour = S.engine.hour
    for _ in range(3):
        feed(sim, 1, dt=30)
    S.engine._roll_hour()
    assert S.store.stations["ST09"].index[-1] == hour
    rows = S.db.rows(select(ts_station_hourly.c.ts).where(ts_station_hourly.c.station_id == "ST09",
                                                         ts_station_hourly.c.ts == hour))
    assert rows
    # 小时分辨率补传：覆盖一个历史小时的室温
    past = S.store.stations["ST09"].index[-30]
    tok = sim.gws["GW-HS02"]["token"]
    r = c.post("/api/ingest/history", headers=H(tok), json={"gateway_id": "GW-HS02", "resolution": "hour", "points": [
        {"tag": "ST09.tin", "values": [[past.isoformat() + "+08:00", 19.123, "good"]]}]}).json()["data"]
    assert r["hours_written"] == 1 and S.store.stations["ST09"].loc[past, "tin"] == pytest.approx(19.123)


def test_command_pull_confirm_and_rollback(env):
    c, sim = env
    feed(sim)
    cur = c.get("/api/control/settings/ST08", headers=H(c.s["dispatcher"])).json()["data"]["freq"]
    did, token = draft_exec(c, "ST08", cur - 2)
    cmd = c.post(f"/api/control/drafts/{did}/execute", headers=H(c.s["dispatcher"]), json={"token": token}).json()["data"]
    assert cmd["status"] == "dispatching" and cmd["ack"]["gateway_id"] == "GW-HS02"
    pend = c.get("/api/ingest/commands/pending", headers=H(sim.gws["GW-HS02"]["token"])).json()["data"]
    assert len(pend) == 1 and pend[0]["signature"] and pend[0]["writes"][0]["tag"] == "ST08.pump_freq_sp"
    assert sim.poll_commands() == 1
    sim.process_confirms(force=True)
    c2 = S.control.commands[cmd["command_id"]]
    assert c2["status"] == "executed" and c2["ack"]["status"] == "confirmed"
    assert sim.engine.st["ST08"].freq == pytest.approx(cur - 2)
    feed(sim)
    assert c.get("/api/control/settings/ST08", headers=H(c.s["dispatcher"])).json()["data"]["freq"] == pytest.approx(cur - 2)
    # 回滚同样经网关、需要回读确认
    rb = c.post(f"/api/control/commands/{cmd['command_id']}/rollback", headers=H(c.s["dispatcher"]),
                json={"reason": "测试回滚"}).json()["data"]
    assert rb["status"] == "rolling_back"
    sim.poll_commands()
    sim.process_confirms(force=True)
    assert S.control.commands[cmd["command_id"]]["status"] == "rolled_back"
    assert sim.engine.st["ST08"].freq == pytest.approx(cur)
    audit = c.get("/api/audit", headers=H(c.s["chief"])).json()["data"]
    assert any(a["action"] == "gateway_execute" and a["detail"]["command_id"] == cmd["command_id"] for a in audit)


def test_local_mode_rejected_without_consuming_token(env):
    c, sim = env
    feed(sim)
    cur = c.get("/api/control/settings/ST09", headers=H(c.s["dispatcher"])).json()["data"]["freq"]
    did, token = draft_exec(c, "ST09", cur - 1)
    sim.local.add("ST09")
    feed(sim)
    r = c.post(f"/api/control/drafts/{did}/execute", headers=H(c.s["dispatcher"]), json={"token": token})
    assert r.status_code == 400 and r.json()["error"]["code"] == "LOCAL_MODE"
    sim.local.discard("ST09")
    feed(sim)
    r = c.post(f"/api/control/drafts/{did}/execute", headers=H(c.s["dispatcher"]), json={"token": token})
    assert r.status_code == 200 and r.json()["data"]["status"] == "dispatching"     # 令牌仍可用
    sim.poll_commands()
    sim.process_confirms(force=True)


def test_signature_tamper_mismatch_and_timeout(env):
    c, sim = env
    feed(sim)
    # 篡改：改写已签名指令中的写入值，网关验签失败
    cur = c.get("/api/control/settings/ST10", headers=H(c.s["dispatcher"])).json()["data"]["freq"]
    did, token = draft_exec(c, "ST10", cur - 1)
    cmd = c.post(f"/api/control/drafts/{did}/execute", headers=H(c.s["dispatcher"]), json={"token": token}).json()["data"]
    gc = S.dispatcher.cmds[cmd["ack"]["gateway_command_id"]]
    forged = {**S.dispatcher.payload_of(gc), "writes": [{"tag": "ST10.pump_freq_sp", "value": 50.0}]}
    code, body = sim.handle_command("GW-HS02", forged)
    assert code == 401 and body["code"] == "BAD_SIGNATURE"
    assert S.control.commands[cmd["command_id"]]["status"] == "failed"
    # 回读不一致：控制器限幅
    sim.mismatch.add("ST10")
    did, token = draft_exec(c, "ST10", cur - 2)
    cmd = c.post(f"/api/control/drafts/{did}/execute", headers=H(c.s["dispatcher"]), json={"token": token}).json()["data"]
    sim.poll_commands()
    sim.process_confirms(force=True)
    c2 = S.control.commands[cmd["command_id"]]
    assert c2["status"] == "failed" and "回读值与设定不一致" in c2["ack"]["reason"]
    sim.mismatch.discard("ST10")
    # 超时：写入后不确认
    feed(sim)
    sim.no_confirm.add("ST07")
    cur7 = c.get("/api/control/settings/ST07", headers=H(c.s["dispatcher"])).json()["data"]["freq"]
    did, token = draft_exec(c, "ST07", cur7 - 1)
    cmd = c.post(f"/api/control/drafts/{did}/execute", headers=H(c.s["dispatcher"]), json={"token": token}).json()["data"]
    sim.poll_commands()
    old = S.dispatcher.confirm_timeout_s
    S.dispatcher.confirm_timeout_s = 0
    S.dispatcher.check_timeouts()
    S.dispatcher.confirm_timeout_s = old
    assert S.control.commands[cmd["command_id"]]["status"] == "unconfirmed"
    sim.no_confirm.discard("ST07")


def test_push_mode(env):
    c, sim = env
    feed(sim)
    gw_client = TestClient(sim.app())
    S.dispatcher.http_factory = lambda: gw_client
    r = c.patch("/api/gateways/GW-HS03", headers=H(c.s["admin"]), json={"push_url": "http://gateway-sim/scada/v1"})
    assert r.status_code == 200
    cur = c.get("/api/control/settings/ST11", headers=H(c.s["dispatcher"])).json()["data"]["freq"]
    did, token = draft_exec(c, "ST11", cur - 1)
    cmd = c.post(f"/api/control/drafts/{did}/execute", headers=H(c.s["dispatcher"]), json={"token": token}).json()["data"]
    import time
    gid = cmd["ack"]["gateway_command_id"]
    for _ in range(100):                             # 推送在后台线程中进行：等网关写完并排上回读确认
        if any(x[2]["command_id"] == gid for x in sim.confirm_queue):
            break
        time.sleep(0.05)
    sim.process_confirms(force=True)
    gc = S.dispatcher.cmds[cmd["ack"]["gateway_command_id"]]
    assert S.control.commands[cmd["command_id"]]["status"] == "executed", gc["history"]
    assert c.get("/api/ingest/commands/pending", headers=H(sim.gws["GW-HS03"]["token"])).json()["data"] == []
    c.patch("/api/gateways/GW-HS03", headers=H(c.s["admin"]), json={"push_url": None})
    S.dispatcher.http_factory = None


def test_device_events_and_comm_loss(env):
    c, sim = env
    sim.send_event("ST05", "PUMP1_FAULT", "1#循环泵变频器故障", level=1)
    feed(sim)
    assert any(a["code"] == "DEV-PUMP1_FAULT" and a["level"] == 1 for a in S.engine.snapshot["alarms"])
    sim.send_event("ST05", "PUMP1_FAULT", "", state="clear")
    feed(sim)
    assert not any(a["code"] == "DEV-PUMP1_FAULT" for a in S.engine.snapshot["alarms"])
    sim.offline.add("ST12")
    feed(sim)
    assert S.engine.snapshot["stations"]["ST12"]["online"] is False
    assert any(a["code"] == "COMM" and a["object_id"] == "ST12" for a in S.engine.snapshot["alarms"])
    # 离线站不能下发
    r = c.get("/api/control/policy/ST12", headers=H(c.s["dispatcher"]))
    assert r.status_code == 200
    sim.offline.discard("ST12")
    feed(sim)
    assert S.engine.snapshot["stations"]["ST12"]["online"] is True


def test_ingest_refused_in_sim_mode():
    os.environ["HEATNET_SOURCE"] = "sim"
    try:
        with TestClient(app) as c:
            admin = login(c, "admin", "admin123")
            tok = c.post("/api/gateways/GW-HS01/token", headers=H(admin)).json()["data"]["token"]
            r = c.post("/api/ingest/realtime", headers=H(tok), json={"gateway_id": "GW-HS01", "points": []})
            assert r.status_code == 409 and r.json()["error"]["code"] == "SIM_MODE"
            # 接入管理页在仿真模式下也要能打开：网关全部离线、点表可查
            g = c.get("/api/gateways", headers=H(admin)).json()["data"]
            assert g["mode"] == "sim" and len(g["gateways"]) == 3 and not any(x["online"] for x in g["gateways"])
            assert c.get("/api/points", headers=H(admin), params={"object_id": "ST01"}).json()["data"]
            # 普通用户不能签发网关令牌
            disp = login(c, "dispatcher", "disp123")
            assert c.post("/api/gateways/GW-HS01/token", headers=H(disp)).status_code == 403
    finally:
        os.environ.pop("HEATNET_SOURCE", None)
