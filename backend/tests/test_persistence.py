"""数据库持久化：重启（同一数据库上重新执行应用生命周期）后，登录、令牌、调控、审计、熔断、报警、业务记录、历史都保留。"""
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import alarm_log, asset_customers, asset_stations, ts_station_hourly
from app.main import S, app


def H(tok):
    return {"Authorization": f"Bearer {tok}"}


def login(c, u, pw):
    r = c.post("/api/auth/login", json={"username": u, "password": pw})
    assert r.status_code == 200, r.text
    return r.json()["data"]["token"]


def test_state_survives_restart():
    with TestClient(app) as c:
        chief, disp = login(c, "chief", "chief123"), login(c, "dispatcher", "disp123")
        logged_out = login(c, "manager", "mgr123")
        c.post("/api/auth/logout", headers=H(logged_out))
        agent = c.post("/api/auth/agent-tokens", headers=H(disp), json={"agent": "持久化测试", "profile": "analyst"}).json()["data"]["token"]
        # 一次完整调控：草拟 → 校验 → 审批 → 下发
        freq = c.get("/api/control/settings/ST09", headers=H(disp)).json()["data"]["freq"]
        did = c.post("/api/control/drafts", headers=H(disp), json={"station_id": "ST09", "param": "pump_frequency",
                                                                     "value": freq - 1}).json()["data"]["draft_id"]
        c.post(f"/api/control/drafts/{did}/check", headers=H(disp))
        c.post(f"/api/control/drafts/{did}/request-approval", headers=H(disp), json={})
        c.post(f"/api/control/drafts/{did}/approve", headers=H(chief), json={"comment": "同意"})
        token = c.get(f"/api/control/drafts/{did}", headers=H(disp)).json()["data"]["approval"]["token"]
        cmd = c.post(f"/api/control/drafts/{did}/execute", headers=H(disp), json={"token": token}).json()["data"]
        # 人工熔断、工单、用户
        c.post("/api/breaker/HS03/trip", headers=H(chief), json={"comment": "检修"})
        wo = c.post("/api/ops/workorders", headers=H(disp), json={"type": "巡检", "object_id": "ST11",
                                                                   "description": "持久化测试巡检"}).json()["data"]
        admin = login(c, "admin", "admin123")
        r = c.post("/api/users", headers=H(admin), json={"username": "li_op", "name": "李操作", "role": "dispatcher",
                                                         "sources": ["HS01"], "password": "pass12345"})
        assert r.status_code == 200, r.text
        n_alarm = len(S.engine.alarm_log)
        hist_rows = S.db.count(ts_station_hourly)

    with TestClient(app) as c:                                  # 重启
        assert c.get("/api/auth/me", headers=H(chief)).status_code == 200           # 密钥持久化：旧会话仍有效
        assert c.get("/api/auth/me", headers=H(agent)).status_code == 200           # 委托令牌登记簿持久化
        assert c.get("/api/auth/me", headers=H(logged_out)).status_code == 401      # 注销仍然有效
        d = c.get(f"/api/control/drafts/{did}", headers=H(disp)).json()["data"]
        assert d["status"] == "executed"
        cmds = c.get("/api/control/commands", headers=H(disp)).json()["data"]
        assert any(x["command_id"] == cmd["command_id"] for x in cmds)
        # 已执行草案的令牌重启后也不能再用（used_tokens 在内存中，靠草案状态拦截）
        r = c.post(f"/api/control/drafts/{did}/execute", headers=H(disp), json={"token": token})
        assert r.status_code == 400 and r.json()["error"]["code"] == "TOKEN_INVALID"
        audit = c.get("/api/audit", headers=H(chief)).json()["data"]
        assert any(a["action"] == "execute" and a["detail"].get("command_id") == cmd["command_id"] for a in audit)
        br = {x["network_id"]: x for x in c.get("/api/breaker", headers=H(chief)).json()["data"]}
        assert br["HS03"]["state"] == "tripped" and br["HS03"]["manual"]
        assert c.get(f"/api/ops/workorders/{wo['workorder_id']}", headers=H(disp)).status_code == 200
        assert login(c, "li_op", "pass12345")
        assert len(S.engine.alarm_log) >= n_alarm
        assert S.db.count(ts_station_hourly) >= hist_rows
        # 重启前未恢复的报警记录以启动时刻结束，不会重复显示为活动
        rows = S.db.rows(select(alarm_log.c.alarm_id, alarm_log.c.active))
        active_ids = [r["alarm_id"] for r in rows if r["active"]]
        assert len(active_ids) == len(set(active_ids))


def test_user_management_rules():
    with TestClient(app) as c:
        admin, disp = login(c, "admin", "admin123"), login(c, "dispatcher", "disp123")
        assert c.get("/api/users", headers=H(disp)).status_code == 403
        r = c.post("/api/users", headers=H(admin), json={"username": "x", "role": "dispatcher", "password": "pass12345"})
        assert r.status_code == 400 and r.json()["error"]["code"] == "BAD_USERNAME"
        r = c.post("/api/users", headers=H(admin), json={"username": "wang_a", "role": "nosuch", "password": "pass12345"})
        assert r.status_code == 400
        r = c.post("/api/users", headers=H(admin), json={"username": "wang_a", "role": "manager", "password": "123"})
        assert r.json()["error"]["code"] == "WEAK_PASSWORD"
        assert c.post("/api/users", headers=H(admin), json={"username": "wang_a", "role": "manager", "password": "pass12345"}).status_code == 200
        tok = login(c, "wang_a", "pass12345")
        c.patch("/api/users/wang_a", headers=H(admin), json={"active": False})
        assert c.get("/api/auth/me", headers=H(tok)).status_code == 401                # 停用后已有会话失效
        r = c.post("/api/auth/login", json={"username": "wang_a", "password": "pass12345"})
        assert r.status_code == 403 and r.json()["error"]["code"] == "ACCOUNT_DISABLED"
        r = c.patch("/api/users/admin", headers=H(admin), json={"role": "manager"})
        assert r.json()["error"]["code"] == "LAST_ADMIN"
        # 修改自己的密码
        assert c.post("/api/auth/password", headers=H(disp), json={"old_password": "bad", "new_password": "newpass123"}).status_code == 400
        assert c.post("/api/auth/password", headers=H(disp), json={"old_password": "disp123", "new_password": "newpass123"}).status_code == 200
        assert login(c, "dispatcher", "newpass123")
        # 演示账号列表不再显示已改密码的账号
        demo = {a["username"] for a in c.get("/api/auth/demo-accounts").json()["data"]}
        assert "dispatcher" not in demo and "chief" in demo


def test_asset_tables_seeded():
    with TestClient(app):
        assert S.db.count(asset_stations) == 13
        assert S.db.count(asset_customers) == len(S.ops.md.customers) > 3000
