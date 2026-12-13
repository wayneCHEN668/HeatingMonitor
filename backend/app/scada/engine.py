"""SCADA 模式实时引擎：不做仿真，用网关上报的最新值生成与仿真模式同结构的实时快照。

报警判定、整点积分入库、今日累计、报警记录持久化都沿用 Engine 的实现；因此前端、统计、AI、报告、熔断不需要区分模式。
通讯状态判定：网关心跳（35 秒内）报告该站在线，且最近 30 秒内收到过质量为 good 的二次供温数据。
"""
from __future__ import annotations

import time

from ..config import CP, SOURCE_BY_ID, SOURCES
from ..sim.history import elec_price, now_local
from ..sim.realtime import Engine

STALE_S = 30.0
HEARTBEAT_S = 35.0
GOOD = ("good",)


class ScadaEngine(Engine):
    mode = "scada"

    def __init__(self, store, db=None):
        self.latest: dict[str, dict] = {}          # tag -> {v, ts, q, rx}
        self.links: dict[str, dict] = {}           # object_id -> {online, remote, last_seen, gateway_id, rx}
        self.gw_seen: dict[str, float] = {}        # gateway_id -> 最近心跳 epoch
        self.device_events: dict[str, tuple] = {}  # event key -> (级别, 代码, 对象, 对象名, 内容)
        super().__init__(store, db=db)
        self.alarm_hooks.append(lambda: list(self.device_events.values()))

    # ---------- 输入 ----------
    def ingest(self, tag: str, value, ts: str, quality: str):
        cur = self.latest.get(tag)
        if cur and cur["ts"] > ts:                 # 乱序到达的旧值不覆盖新值
            return
        self.latest[tag] = {"v": value, "ts": ts, "q": quality, "rx": time.time()}

    def _val(self, tag: str, default=None, require_good: bool = True):
        x = self.latest.get(tag)
        if x is None or (require_good and x["q"] not in GOOD) or time.time() - x["rx"] > STALE_S * 4:
            return default
        return x["v"]

    def object_online(self, oid: str) -> bool:
        link = self.links.get(oid)
        now = time.time()
        if link is not None and now - link.get("rx", 0) < HEARTBEAT_S and not link.get("online", True):
            return False
        gw = link.get("gateway_id") if link else None
        if gw and now - self.gw_seen.get(gw, 0) > HEARTBEAT_S * 3:
            return False                           # 网关心跳丢失（连续 3 次以上）
        key = f"{oid}.ts2" if not oid.startswith("HS") else f"{oid}.ts1"
        x = self.latest.get(key)
        return bool(x and x["q"] in GOOD and now - x["rx"] < STALE_S)

    # ---------- 推进 ----------
    def tick(self, dt: float):
        self.t = time.time()
        now = now_local()
        if now.replace(minute=0, second=0, microsecond=0) > self.hour:
            self._roll_hour()
            self.hour = now.replace(minute=0, second=0, microsecond=0)
        prev = self.snapshot.get("stations", {}) if self.snapshot else {}
        tout = self._val("NET.tout", self.snapshot.get("tout") if self.snapshot else None)
        if tout is None:
            tout = float(self.store.frame("NET")["tout"].iloc[-1])
        tout = float(tout)
        price = float(elec_price([now.hour])[0])
        stations, by_src = {}, {s.id: [] for s in SOURCES}
        for sid, s in self.st.items():
            cfg = s.model.cfg
            online = self.object_online(sid)
            if online:
                g = lambda m, d: self._val(f"{sid}.{m}", d)  # noqa: E731
                d = s.d
                ts1, tr1, g1 = float(g("ts1", d["ts1"])), float(g("tr1", d["tr1"])), float(g("g1", d["g1"]))
                ts2, tr2, g2 = float(g("ts2", d["ts2"])), float(g("tr2", d["tr2"])), float(g("g2", d["g2"]))
                q1 = g("q1_mw", None)
                q1 = float(q1) if q1 is not None else g1 / 3.6 * CP * (ts1 - tr1) / 1000
                q2 = g2 / 3.6 * CP * (ts2 - tr2) / 1000
                s.mode = g("mode", s.mode)
                curve = g("curve", None)
                if isinstance(curve, list) and len(curve) == len(s.curve):
                    s.curve = [[float(a), float(b)] for a, b in curve]
                s.ts2_fixed = float(g("ts2_sp", s.ts2_fixed))
                s.valve_set = float(g("valve_sp", s.valve_set))
                s.freq = float(g("pump_freq_sp", s.freq))
                valve = float(g("valve", s.valve_pos))
                s.valve_pos = valve
                tin = float(g("tin", d["tin"]))
                ts2_set = g("ts2_set", d.get("ts2_set"))
                ts2_set = float(ts2_set) if ts2_set is not None else ts2
                s.d.update({"ts1": ts1, "tr1": tr1, "g1": g1, "ts2": ts2, "tr2": tr2, "g2": g2, "heat_mw": q1,
                            "tin": tin, "ts2_set": ts2_set})
                makeup = float(g("makeup_tph", cfg.makeup_base))
                pump_kw = float(g("pump_kw", 0.0))
                rec = {
                    "id": sid, "name": cfg.name, "source_id": cfg.source_id, "online": True, "mode": s.mode,
                    "tout": tout, "ts1": ts1, "tr1": tr1, "p1s": float(g("p1s", 0.0)), "p1r": float(g("p1r", 0.0)),
                    "g1": g1, "ts2": ts2, "tr2": tr2, "p2s": float(g("p2s", 0.0)), "p2r": float(g("p2r", 0.0)),
                    "g2": g2, "ts2_set": ts2_set, "valve": valve, "valve_set": s.valve_set, "tin": tin,
                    "heat_mw": q1, "q1_mw": q1, "q2_mw": q2, "pump_freq": float(g("pump_freq", s.freq)),
                    "pump_kw": pump_kw, "makeup_tph": makeup, "tank_level": float(g("tank_level", 0.0)),
                    "valve_sat": valve > 99 and ts2 < ts2_set - 1.5, "autonomy": cfg.autonomy, "system": cfg.system,
                    "area": cfg.area, "remote": bool(int(g("remote", 1))), "plc_fault": bool(int(g("plc_fault", 0))),
                }
                if dt > 0:
                    h = s.hour_sum
                    for k in ("tout", "ts1", "tr1", "g1", "ts2", "tr2", "g2", "ts2_set", "valve", "tin",
                              "p1s", "p1r", "p2s", "p2r", "heat_mw", "q1_mw", "q2_mw", "pump_freq"):
                        h[k] = h.get(k, 0.0) + rec[k] * dt
                    h["elec_kwh"] = h.get("elec_kwh", 0.0) + (pump_kw + 3) * dt / 3600
                    h["water_t"] = h.get("water_t", 0.0) + makeup * dt / 3600
                    h["_t"] = h.get("_t", 0.0) + dt
            else:
                base = prev.get(sid) or self._fallback(sid, s, tout)
                rec = {**base, "online": False}
            stations[sid] = rec
            by_src[cfg.source_id].append(rec)
        sources = {src.id: self._source_rec(src, by_src[src.id], tout, dt, price) for src in SOURCES}
        self.snapshot = {
            "ts": now.isoformat(timespec="seconds"), "tout": tout, "stations": stations, "sources": sources,
            "network": {
                "heat_mw": sum(x["heat_mw"] for x in sources.values()),
                "capacity_mw": sum(s.capacity_mw for s in SOURCES),
                "flow_tph": sum(x["g"] for x in sources.values()),
                "tin_avg": sum(x["tin"] for x in stations.values()) / len(stations),
                "online": sum(1 for x in stations.values() if x["online"]), "total": len(stations),
                "area": sum(c.area for c in (st.model.cfg for st in self.st.values())), "elec_price": price,
            },
            "source_mode": "scada",
        }
        self._eval_alarms()
        self.snapshot["alarms"] = self.active_alarms()
        self.snapshot["today"] = self.today_totals()

    def _fallback(self, sid, s, tout):
        cfg = s.model.cfg
        d = s.d
        return {"id": sid, "name": cfg.name, "source_id": cfg.source_id, "online": False, "mode": s.mode, "tout": tout,
                "ts1": d["ts1"], "tr1": d["tr1"], "p1s": 0.0, "p1r": 0.0, "g1": d["g1"], "ts2": d["ts2"], "tr2": d["tr2"],
                "p2s": 0.0, "p2r": 0.0, "g2": d["g2"], "ts2_set": d.get("ts2_set", d["ts2"]), "valve": s.valve_pos,
                "valve_set": s.valve_set, "tin": d["tin"], "heat_mw": d["heat_mw"], "q1_mw": d["heat_mw"],
                "q2_mw": d["heat_mw"], "pump_freq": s.freq, "pump_kw": 0.0, "makeup_tph": 0.0, "tank_level": 0.0,
                "valve_sat": False, "autonomy": cfg.autonomy, "system": cfg.system, "area": cfg.area,
                "remote": True, "plc_fault": False}

    def _source_rec(self, src, recs, tout, dt, price):
        sid = src.id
        g = lambda m, d=0.0: self._val(f"{sid}.{m}", d)  # noqa: E731
        online = self.object_online(sid)
        prev = (self.snapshot.get("sources", {}) if self.snapshot else {}).get(sid)
        heat = float(g("heat_mw", sum(r["heat_mw"] for r in recs) * 1.03))
        units = []
        for u in src.units:
            running = bool(int(self._val(f"{sid}.{u['id']}.running", 0) or 0))
            item = {**u, "running": running, "load": float(self._val(f"{sid}.{u['id']}.load", 0.0) or 0.0)}
            if u["type"] == "pump":
                item["freq"] = float(self._val(f"{sid}.{u['id']}.freq", 0.0) or 0.0)
            units.append(item)
        rec = {"id": sid, "name": src.name, "kind": src.kind, "tout": tout, "online": online,
               "ts1": float(g("ts1", prev["ts1"] if prev else 0.0)), "tr1": float(g("tr1", prev["tr1"] if prev else 0.0)),
               "g": float(g("g", sum(r["g1"] for r in recs))), "p_s": float(g("p_s", src.p_supply)),
               "p_r": float(g("p_r", src.p_return)), "heat_mw": heat, "capacity_mw": src.capacity_mw,
               "load_pct": heat / src.capacity_mw * 100, "pump_kw": float(g("pump_kw")),
               "makeup_tph": float(g("makeup_tph")), "units": units}
        extra_keys = {"chp": ("steam_tph", "steam_p", "steam_t"), "gas": ("gas_nm3h", "eff"),
                      "heatpump": ("hp_mw", "eb_mw", "tank_dis_mw", "tank_soc", "cop", "power_kw")}[src.kind]
        for k in extra_keys:
            rec[k] = float(g(k))
        if src.kind == "heatpump":
            self.tank_soc = rec["tank_soc"]
        if dt > 0 and online:
            h = self.src_hour_sum[sid]
            for k in ("tout", "ts1", "tr1", "g", "p_s", "p_r", "heat_mw"):
                h[k] = h.get(k, 0.0) + rec[k] * dt
            prod_kw = rec.get("power_kw", 0.0)
            gas = rec.get("gas_nm3h", 0.0)
            steam = rec.get("steam_tph", 0.0)
            h["elec_kwh"] = h.get("elec_kwh", 0.0) + (rec["pump_kw"] + 40 + prod_kw) * dt / 3600
            h["water_t"] = h.get("water_t", 0.0) + rec["makeup_tph"] * dt / 3600
            h["gas_nm3"] = h.get("gas_nm3", 0.0) + gas * dt / 3600
            h["steam_t"] = h.get("steam_t", 0.0) + steam * dt / 3600
            h["cost_yuan"] = h.get("cost_yuan", 0.0) + (
                (gas * 3.2 if src.kind == "gas" else 0) + (heat * 3.6 * 42 if src.kind == "chp" else 0)
                + (rec["pump_kw"] + 40 + prod_kw) * price + rec["makeup_tph"] * 6.5) * dt / 3600
            h["_t"] = h.get("_t", 0.0) + dt
        return rec

    # ---------- 设备事件 ----------
    def device_event(self, ev: dict):
        oid = ev["object_id"]
        key = f"{oid}-DEV-{ev['code']}"
        if ev.get("state", "raise") == "clear":
            self.device_events.pop(key, None)
            return
        name = SOURCE_BY_ID[oid].name if oid in SOURCE_BY_ID else self.st[oid].model.cfg.name
        self.device_events[key] = (int(ev.get("level", 2)), f"DEV-{ev['code']}", oid, name,
                                   f"设备报警：{ev.get('message') or ev['code']}")
