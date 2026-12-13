"""采集网关模拟器。

用内置机理仿真充当“现场”（热源 DCS、热力站 PLC、室温采集器），按对接指南的接口与平台通信：
  · 每 2 秒上报实时数据（POST /api/ingest/realtime，按点表过滤，带序号便于平台去重）；
  · 每 10 秒上报心跳（链路在线、远程/就地状态）；
  · 拉取待执行指令（GET /api/ingest/commands/pending），验签、校验有效期/白名单/量程/就地状态后写入“PLC”，
    回读设定值并回调结果（accepted → written → confirmed / rejected）；
  · 可选启动推送接口（--serve），实现指南 5.1–5.6 的网关侧接口，供平台推送模式调用；
  · 故障注入：就地控制、通讯中断、设备报警、回读不一致、不确认（用于验证平台的拒绝、失败、超时处理）。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.scada.dispatch import verify_signature
from app.sim.history import TZ, HistoryStore
from app.sim.realtime import Engine

log = logging.getLogger("gateway_sim")

STATION_READ = ["ts1", "tr1", "p1s", "p1r", "g1", "q1_mw", "ts2", "tr2", "p2s", "p2r", "g2", "valve", "pump_freq",
                "pump_kw", "makeup_tph", "tank_level", "tin", "ts2_set"]
SOURCE_READ = ["ts1", "tr1", "p_s", "p_r", "g", "heat_mw", "pump_kw", "makeup_tph", "steam_tph", "steam_p", "steam_t",
               "gas_nm3h", "eff", "hp_mw", "eb_mw", "tank_dis_mw", "tank_soc", "cop", "power_kw"]


def iso_now() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


class GatewaySimulator:
    def __init__(self, tokens: list[str], platform: str = "http://127.0.0.1:8000", client: httpx.Client | None = None,
                 local: set[str] | None = None, offline: set[str] | None = None, mismatch: set[str] | None = None,
                 no_confirm: set[str] | None = None, confirm_delay: float = 1.0):
        self.http = client or httpx.Client(base_url=platform, timeout=15)
        self.store = HistoryStore(seed=2027)
        self.engine = Engine(self.store)
        self.local, self.offline = set(local or ()), set(offline or ())
        self.mismatch, self.no_confirm = set(mismatch or ()), set(no_confirm or ())
        self.confirm_delay = confirm_delay
        self.events_out: list[dict] = []
        self.gws: dict[str, dict] = {}
        self.processed: dict[str, dict] = {}         # command_id -> {status, reason, readback}
        self.confirm_queue: list[tuple[float, str, dict]] = []
        self.counters: dict[str, float] = {}
        self.lock = threading.RLock()
        self.public_key = None
        self._last_hb = 0.0
        for tok in tokens:
            me = self._get("/api/auth/me", tok)
            gid = me["username"]
            pm = self._get(f"/api/ingest/point-map?gateway_id={gid}", tok)
            self.public_key = pm["public_key"]
            pts = {p["tag"]: p for p in pm["points"]}
            self.gws[gid] = {"token": tok, "sources": me["scope"]["sources"], "stations": me["scope"]["stations"],
                             "points": pts, "seq": int(time.time() * 1000) % 1_000_000_000, "version": pm["version"]}
        log.info("网关模拟器就绪：%s", {g: len(v["points"]) for g, v in self.gws.items()})

    # ---------- HTTP ----------
    def _h(self, tok):
        return {"Authorization": f"Bearer {tok}"}

    def _get(self, path, tok):
        r = self.http.get(path, headers=self._h(tok))
        r.raise_for_status()
        return r.json()["data"]

    def _post(self, path, tok, body):
        r = self.http.post(path, headers=self._h(tok), json=body)
        if r.status_code >= 400:
            log.warning("POST %s -> %s %s", path, r.status_code, r.text[:200])
        return r

    # ---------- 现场数据 ----------
    def _counter(self, key: str, rate_per_h: float, dt: float) -> float:
        self.counters[key] = self.counters.get(key, 1000.0) + rate_per_h * dt / 3600
        return round(self.counters[key], 3)

    def points_for(self, gid: str, dt: float = 2.0) -> list[dict]:
        snap = self.engine.snapshot
        ts = iso_now()
        pts, allowed = [], self.gws[gid]["points"]

        def add(tag, v, q="good"):
            if tag in allowed and v is not None:
                pts.append({"tag": tag, "value": v if isinstance(v, (str, list)) else round(float(v), 4), "ts": ts,
                            "quality": q})

        add("NET.tout", snap["tout"])
        for sid in self.gws[gid]["stations"]:
            if sid in self.offline:
                continue
            r, s = snap["stations"][sid], self.engine.st[sid]
            for m in STATION_READ:
                add(f"{sid}.{m}", r.get(m))
            add(f"{sid}.pump_run", 1)
            add(f"{sid}.remote", 0 if sid in self.local else 1)
            add(f"{sid}.plc_fault", 0)
            add(f"{sid}.mode", s.mode)
            add(f"{sid}.curve", [[float(a), float(b)] for a, b in s.curve])
            add(f"{sid}.ts2_sp", s.ts2_fixed)
            add(f"{sid}.valve_sp", s.valve_set)
            add(f"{sid}.pump_freq_sp", s.freq)
            add(f"{sid}.heat_gj_total", self._counter(f"{sid}.heat", r["heat_mw"] * 3.6, dt))
            add(f"{sid}.water_total", self._counter(f"{sid}.water", r["makeup_tph"], dt))
            add(f"{sid}.elec_total", self._counter(f"{sid}.elec", r["pump_kw"] + 3, dt))
        for hid in self.gws[gid]["sources"]:
            r = snap["sources"][hid]
            for m in SOURCE_READ:
                add(f"{hid}.{m}", r.get(m))
            for u in r["units"]:
                add(f"{hid}.{u['id']}.running", 1 if u.get("running") else 0)
                add(f"{hid}.{u['id']}.load", u.get("load", 0))
                if u["type"] == "pump":
                    add(f"{hid}.{u['id']}.freq", u.get("freq", 0))
            add(f"{hid}.heat_gj_total", self._counter(f"{hid}.heat", r["heat_mw"] * 3.6, dt))
            add(f"{hid}.elec_total", self._counter(f"{hid}.elec", r["pump_kw"] + 40 + r.get("power_kw", 0), dt))
        return pts

    def push_realtime(self, dt: float = 2.0) -> dict:
        out = {}
        for gid, g in self.gws.items():
            g["seq"] += 1
            r = self._post("/api/ingest/realtime", g["token"], {"gateway_id": gid, "seq": g["seq"], "sent_at": iso_now(),
                                                                "points": self.points_for(gid, dt)})
            out[gid] = r.json().get("data") if r.status_code == 200 else r.json()
        return out

    def heartbeat(self):
        for gid, g in self.gws.items():
            links = [{"object_id": sid, "online": sid not in self.offline, "remote": sid not in self.local,
                      "last_seen": iso_now()} for sid in g["stations"]]
            links += [{"object_id": hid, "online": True, "remote": True, "last_seen": iso_now()} for hid in g["sources"]]
            self._post("/api/ingest/heartbeat", g["token"], {"gateway_id": gid, "ts": iso_now(), "version": "sim-1.0",
                                                             "links": links, "queue": {"pending_points": 0,
                                                                                       "pending_commands": len(self.confirm_queue)}})

    def send_event(self, object_id: str, code: str, message: str, level: int = 2, state: str = "raise"):
        gid = next(g for g, v in self.gws.items() if object_id in v["stations"] or object_id in v["sources"])
        ev = {"event_id": f"{gid}-{int(time.time() * 1000)}", "object_id": object_id, "code": code, "level": level,
              "message": message, "state": state, "ts": iso_now()}
        return self._post("/api/ingest/events", self.gws[gid]["token"], {"gateway_id": gid, "events": [ev]})

    # ---------- 指令 ----------
    def _station_value(self, tag: str):
        sid, m = tag.split(".", 1)
        s = self.engine.st[sid]
        return {"mode": s.mode, "curve": [[float(a), float(b)] for a, b in s.curve], "ts2_sp": s.ts2_fixed,
                "valve_sp": s.valve_set, "pump_freq_sp": s.freq}.get(m)

    def handle_command(self, gid: str, cmd: dict) -> tuple[int, dict]:
        """网关侧处理一条指令（拉取与推送共用）。返回 (HTTP 状态, 响应)。"""
        cid = cmd.get("command_id", "")
        with self.lock:
            if cid in self.processed:
                return 409, {"code": "DUPLICATE", "message": "指令已处理过"}
            reject = None
            if not self.public_key or not verify_signature(self.public_key, cmd):
                reject = (401, "BAD_SIGNATURE", "签名无效")
            elif cmd.get("expires_at", "") < datetime.now(TZ).replace(tzinfo=None).isoformat(timespec="seconds"):
                reject = (410, "EXPIRED", "指令已过有效期")
            elif cmd.get("station_id") not in self.gws[gid]["stations"]:
                reject = (422, "NOT_WRITABLE", "站点不属于本网关")
            elif cmd["station_id"] in self.offline:
                reject = (503, "DEVICE_OFFLINE", "与控制器通讯中断")
            elif cmd["station_id"] in self.local:
                reject = (409, "LOCAL_MODE", "站点处于就地控制")
            else:
                for w in cmd.get("writes", []):
                    p = self.gws[gid]["points"].get(w["tag"])
                    if not p or p["rw"] != "rw":
                        reject = (422, "NOT_WRITABLE", f"{w['tag']} 不在可写白名单")
                        break
                    vals = [b for _, b in w["value"]] if isinstance(w["value"], list) else (
                        [w["value"]] if isinstance(w["value"], (int, float)) else [])
                    lo, hi = p["range_lo"], p["range_hi"]
                    if lo is not None and any(not lo <= float(v) <= hi for v in vals):
                        reject = (422, "OUT_OF_RANGE", f"{w['tag']} 超出网关限值 {lo}–{hi}")
                        break
            if reject:
                self.processed[cid] = {"status": "rejected", "reason": f"{reject[1]} {reject[2]}"}
                self._result(gid, cid, "rejected", reason=f"{reject[1]} {reject[2]}")
                return reject[0], {"code": reject[1], "message": reject[2]}
            self.processed[cid] = {"status": "accepted"}
        self._result(gid, cid, "accepted")
        # 写入“PLC”
        st = self.engine.st[cmd["station_id"]]
        for w in cmd["writes"]:
            m = w["tag"].split(".", 1)[1]
            if m == "mode":
                st.mode = w["value"]
            elif m == "curve":
                st.curve = [[float(a), float(b)] for a, b in w["value"]]
            elif m == "ts2_sp":
                st.ts2_fixed = float(w["value"])
            elif m == "valve_sp":
                st.valve_set = float(w["value"])
            elif m == "pump_freq_sp":
                st.freq = float(w["value"])
        if cmd["station_id"] in self.mismatch:          # 故障注入：控制器限幅，回读与设定不一致
            st.freq = max(30.0, st.freq - 3)
            st.valve_set = max(5.0, st.valve_set - 3)
        self._result(gid, cid, "written")
        self.processed[cid]["status"] = "written"
        if cmd["station_id"] not in self.no_confirm:
            self.confirm_queue.append((time.time() + self.confirm_delay, gid, cmd))
        return 202, {"accepted": True, "gateway_ref": f"W-{cid[-6:]}"}

    def _result(self, gid: str, cid: str, status: str, reason: str = "", readback: dict | None = None):
        self._post(f"/api/ingest/commands/{cid}/result", self.gws[gid]["token"],
                   {"gateway_id": gid, "status": status, "reason": reason, "readback": readback, "ts": iso_now()})

    def process_confirms(self, force: bool = False):
        now = time.time()
        due = [x for x in self.confirm_queue if force or x[0] <= now]
        self.confirm_queue = [x for x in self.confirm_queue if x not in due]
        for _, gid, cmd in due:
            rb = {w["tag"]: self._station_value(w["tag"]) for w in cmd["writes"]}
            self._result(gid, cmd["command_id"], "confirmed", readback=rb)
            self.processed[cmd["command_id"]]["status"] = "confirmed"

    def poll_commands(self) -> int:
        n = 0
        for gid, g in self.gws.items():
            for cmd in self._get(f"/api/ingest/commands/pending?gateway_id={gid}", g["token"]):
                if cmd["command_id"] in self.processed:
                    continue
                self.handle_command(gid, cmd)
                n += 1
        return n

    # ---------- 主循环 ----------
    def step(self, dt: float = 2.0):
        self.engine.tick(dt)
        self.push_realtime(dt)
        if time.time() - self._last_hb >= 10:
            self.heartbeat()
            self._last_hb = time.time()
        self.poll_commands()
        self.process_confirms()

    def run(self, interval: float = 2.0):
        last = time.time()
        while True:
            now = time.time()
            try:
                self.step(now - last)
            except httpx.HTTPError as e:
                log.warning("与平台通信失败：%s（2 秒后重试）", e)
            last = now
            time.sleep(max(0.2, interval - (time.time() - now)))

    # ---------- 推送模式：网关侧接口（指南 5.1–5.6） ----------
    def app(self):
        api = FastAPI(title="采集网关模拟器")
        sim = self

        def gid_of(station_id: str) -> str | None:
            return next((g for g, v in sim.gws.items() if station_id in v["stations"]), None)

        @api.post("/scada/v1/commands")
        async def commands(request: Request):
            cmd = await request.json()
            gid = gid_of(cmd.get("station_id", ""))
            if gid is None:
                return JSONResponse({"code": "NOT_WRITABLE", "message": "站点不属于本网关"}, status_code=422)
            code, body = sim.handle_command(gid, cmd)
            return JSONResponse(body, status_code=code)

        @api.get("/scada/v1/commands/{command_id}")
        def command_status(command_id: str):
            x = sim.processed.get(command_id)
            return JSONResponse(x or {"code": "NOT_FOUND"}, status_code=200 if x else 404)

        @api.post("/scada/v1/read")
        async def read(request: Request):
            tags = (await request.json()).get("tags", [])
            vals = []
            for t in tags:
                gid = gid_of(t.split(".", 1)[0]) or next(iter(sim.gws))
                pt = {p["tag"]: p for p in sim.points_for(gid, 0)}.get(t)
                vals.append(pt or {"tag": t, "value": None, "quality": "bad"})
            return {"values": vals}

        @api.get("/scada/v1/tags")
        def tags(prefix: str = ""):
            return {"tags": [{"field_tag": p["field_tag"], "tag": p["tag"], "description": p["description"],
                              "unit": p["unit"], "rw": p["rw"]} for g in sim.gws.values() for p in g["points"].values()
                             if p["field_tag"].startswith(prefix)]}

        @api.get("/scada/v1/health")
        def health():
            return {"ok": True, "version": "sim-1.0", "links_online": sum(len(v["stations"]) for v in sim.gws.values()) - len(sim.offline),
                    "links_total": sum(len(v["stations"]) for v in sim.gws.values()), "time": iso_now()}

        return api
