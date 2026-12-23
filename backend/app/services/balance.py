"""二网平衡服务：单元台账、观察期、周期调节、稳态记录与套用（docs/二网平衡设计.md）。

现场读写经 UnitBus 接口；目前只有仿真实现 SimBus。所有运行状态写透到数据库，进程重启后未结束的过程继续运行
（仿真的热力状态按当前阀位重新置稳）。
"""
from __future__ import annotations

import re
import threading
import uuid
from collections import deque
from datetime import datetime, timedelta
from typing import Protocol

from sqlalchemy import delete, select

from ..config import STATION_BY_ID, STATIONS
from ..db import (balance_actions, balance_cycles, balance_runs, balance_samples, balance_settings,
                  balance_snapshot_units, balance_snapshots, balance_units, utcnow)
from ..sim.history import now_local
from ..sim.secondary import StationNetwork
from .balance_algo import (FREEZE_TOUT, FREEZE_TR, RANGES, STABLE_HYSTERESIS, Settings, check_reading, decide,
                           pick_worst, statistics, validate)

SAMPLE_MIN = 5              # 热量表采样间隔（仿真分钟）
AVG_WINDOW_MIN = 10         # 控制取值：最近这段时间采样的均值
WORST_MARGIN_C = 1.5         # 全开单元比最不利点低出这么多时，提示改选
WORST_WINDOW_MIN = 30       # 选最不利点：观察期末这段时间的均值
SIMILAR_PCT = 10.0          # “流量相近”的相对差
MIN_VALID_RATIO = 0.6       # 有效单元低于参与单元的这一比例即暂停
MIN_SUPPLY_C = 30.0
STABLE_MAX_MOVE_PCT = 3.0   # 判定稳态时本周期允许的最大阀位变化
TS2_JUMP_C = 5.0
SPEEDS = (0, 1, 60, 300)    # 仿真加速倍数；0 = 只手动快进
MAX_ADVANCE_PER_TICK = 120
SAMPLE_KEEP_DAYS = 30
RUNNING = ("observing", "adjusting", "stable")
ACTIVE = RUNNING + ("paused",)
STATUS_TEXT = {"idle": "未启动", "observing": "全开观察", "adjusting": "自动调节", "stable": "稳态",
               "paused": "已暂停", "stopped": "已停止"}


class BalanceError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


class UnitBus(Protocol):
    """单元热量表与平衡阀的读写接口。接入现场时用网关实现替换 SimBus。"""

    def read(self, station_id: str) -> dict[str, dict]: ...

    def write(self, station_id: str, unit_id: str, valve_pct: float) -> None: ...


class SimBus:
    def __init__(self, engine, units: dict[str, dict[str, dict]]):
        self.engine = engine
        self.units = units
        self.nets: dict[str, StationNetwork] = {}

    def conditions(self, sid: str) -> dict:
        """站二次侧当前工况（来自实时数据）。"""
        snap = self.engine.snapshot
        r = snap["stations"][sid]
        return {"online": bool(r.get("online", True)), "ts2": float(r["ts2"]), "tr2": float(r["tr2"]),
                "g2": float(r["g2"]), "tout": float(r.get("tout", snap["tout"])),
                "pump_freq": float(r.get("pump_freq") or STATION_BY_ID[sid].pump_freq)}

    def net(self, sid: str) -> StationNetwork:
        n = self.nets.get(sid)
        if n is None:
            c = self.conditions(sid)
            n = StationNetwork(sid, list(self.units[sid].values()), c["g2"], c["ts2"], c["tr2"], c["tout"], c["pump_freq"])
            for uid, u in self.units[sid].items():
                n.units[uid].valve = u["valve_pct"]
            n.settle(c["ts2"], c["tout"], c["pump_freq"])
            self.nets[sid] = n
        return n

    def step(self, sid: str, minutes: float):
        c = self.conditions(sid)
        self.net(sid).step(minutes, c["ts2"], c["tout"], c["pump_freq"])

    def settle(self, sid: str):
        c = self.conditions(sid)
        self.net(sid).settle(c["ts2"], c["tout"], c["pump_freq"])

    def total_flow(self, sid: str) -> float:
        """站二次侧总流量（站内流量计）。"""
        return self.net(sid).hydraulics(self.conditions(sid)["pump_freq"])

    def read(self, sid: str) -> dict[str, dict]:
        n = self.net(sid)
        return {uid: n.read(uid) for uid in self.units[sid]}

    def write(self, sid: str, unit_id: str, valve_pct: float):
        n = self.net(sid)
        n.units[unit_id].valve = valve_pct
        n.hydraulics(self.conditions(sid)["pump_freq"])


def _round(v, n=2):
    return None if v is None else round(float(v), n)


class BalanceService:
    def __init__(self, engine, md, db, audit=None, breaker=None, simulated: bool = True, default_speed: int = 60):
        self.engine, self.db, self.breaker, self.simulated = engine, db, breaker, simulated
        self.audit = audit or (lambda *a: None)
        self.default_speed = default_speed if default_speed in SPEEDS else 60
        self.lock = threading.RLock()
        self.units: dict[str, dict[str, dict]] = {s.id: {} for s in STATIONS}
        self._load_units(md)
        self.settings: dict[str, Settings] = {}
        for r in db.rows(balance_settings.select()):
            self.settings[r["station_id"]] = Settings(**{k: r[k] for k in Settings().to_dict() if r.get(k) is not None})
        self.bus = SimBus(engine, self.units)
        self.runs: dict[str, dict] = {}
        self.buffer: dict[str, deque] = {s.id: deque() for s in STATIONS}
        self._acc: dict[str, float] = {}
        self._last_prune = 0.0
        for rec in (db.load_docs(balance_runs) if simulated else []):
            if rec["status"] in ACTIVE and rec["station_id"] in self.units:
                self.runs[rec["station_id"]] = rec
                self.buffer[rec["station_id"]].append((rec["elapsed_min"], self.bus.read(rec["station_id"])))
        self._prune()

    # ================================================================ 台账
    def _load_units(self, md):
        existing = {r["unit_id"]: r for r in self.db.rows(balance_units.select())}
        by_unit: dict[tuple[str, int], list[float]] = {}
        for c in md.customers.values():
            m = re.search(r"(\d+)单元", c.get("address", ""))
            if m:
                by_unit.setdefault((c["building_id"], int(m.group(1))), []).append(float(c["area_m2"]))
        new = []
        for b in sorted(md.buildings.values(), key=lambda x: x["building_id"]):
            for k in range(1, int(b["units"]) + 1):
                uid = f"{b['building_id']}-U{k}"
                if uid in existing or b["station_id"] not in self.units:
                    continue
                areas = by_unit.get((b["building_id"], k))
                households = len(areas) if areas else b["households"] // b["units"]
                new.append({"unit_id": uid, "station_id": b["station_id"], "building_id": b["building_id"], "unit_no": k,
                            "name": f"{b['name']}{k}单元", "area_m2": round(sum(areas) if areas else households * 90.0, 1),
                            "households": households, "meter_id": f"HM-{uid}", "valve_id": f"BV-{uid}",
                            "participate": True, "offset_c": 0.0, "valve_pct": 100.0, "updated_at": utcnow(),
                            "updated_by": "system"})
        self.db.upsert(balance_units, new)
        for r in sorted([*existing.values(), *new], key=lambda x: x["unit_id"]):
            if r["station_id"] in self.units:
                self.units[r["station_id"]][r["unit_id"]] = dict(r)

    def _save_unit(self, sid: str, uid: str, by: str):
        u = self.units[sid][uid]
        u.update(updated_at=utcnow(), updated_by=by[:32])
        self.db.upsert(balance_units, u)

    def cfg(self, sid: str) -> Settings:
        return self.settings.get(sid) or Settings()

    def _write(self, sid: str, uid: str, pct: float, by: str):
        pct = round(float(pct), 1)
        self.bus.write(sid, uid, pct)
        if self.units[sid][uid]["valve_pct"] != pct:
            self.units[sid][uid]["valve_pct"] = pct
            self._save_unit(sid, uid, by)

    def _station(self, sid: str) -> str:
        if not self.simulated:          # 没有现场对接时绝不能用仿真数据冒充单元读数
            raise BalanceError("UNSUPPORTED", "当前为 SCADA 接入模式，单元热量表与平衡阀的现场对接尚未实现")
        if sid not in self.units or not self.units[sid]:
            raise BalanceError("NOT_FOUND", f"{sid} 没有可调节的楼栋单元")
        return sid

    def _run(self, sid: str, *statuses: str) -> dict:
        run = self.runs.get(self._station(sid))
        if run is None:
            raise BalanceError("NOT_RUNNING", "该站当前没有进行中的平衡过程")
        if statuses and run["status"] not in statuses:
            raise BalanceError("BAD_STATE", f"当前处于“{STATUS_TEXT[run['status']]}”，不能执行该操作")
        return run

    def _save_run(self, run: dict):
        self.db.save_doc(balance_runs, run, station_id=run["station_id"], status=run["status"],
                         started_at=run["started_at"], ended_at=run.get("ended_at"), elapsed_min=run["elapsed_min"],
                         cycle_no=run["cycle_no"], worst_unit_id=run.get("worst_unit_id"))

    def _ts(self, run: dict) -> datetime:
        return datetime.fromisoformat(run["started_at"]).replace(tzinfo=None) + timedelta(minutes=run["elapsed_min"])

    # ================================================================ 读数与评估
    def _sample(self, run: dict):
        sid = run["station_id"]
        readings = self.bus.read(sid)
        buf = self.buffer[sid]
        buf.append((run["elapsed_min"], readings))
        while buf and buf[0][0] < run["elapsed_min"] - WORST_WINDOW_MIN:
            buf.popleft()
        ts = self._ts(run)
        self.db.upsert(balance_samples, [{
            "run_id": run["run_id"], "t_min": run["elapsed_min"], "unit_id": uid, "station_id": sid, "ts": ts,
            "tg_c": r["tg_c"], "tr_c": r["tr_c"], "flow_tph": r["flow_tph"], "heat_kw": r["heat_kw"],
            "valve_pct": r["valve_pct"], "quality": "good" if r["online"] else "offline"} for uid, r in readings.items()])

    def _values(self, sid: str, window: int) -> dict[str, dict]:
        """每个单元最近 window 分钟读数的均值；quality 为空表示数据可用。"""
        buf = self.buffer[sid]
        net = self.bus.net(sid)
        if not buf:
            return self._evaluate_readings(sid, [self.bus.read(sid)], net)
        newest = buf[-1][0]
        return self._evaluate_readings(sid, [r for t, r in buf if t >= newest - window], net)

    def _evaluate_readings(self, sid: str, frames: list[dict], net: StationNetwork) -> dict[str, dict]:
        out = {}
        for uid in self.units[sid]:
            latest = frames[-1][uid]
            rs = [f[uid] for f in frames if f[uid]["online"]]
            avg = {k: (sum(r[k] for r in rs) / len(rs) if rs and latest["online"] else None)
                   for k in ("tg_c", "tr_c", "flow_tph", "heat_kw")}
            design = net.units[uid].design_flow
            out[uid] = {**avg, "online": latest["online"], "design_flow_tph": design,
                        "quality": check_reading(latest["online"], avg["tg_c"], avg["tr_c"], avg["flow_tph"], design)}
        return out

    def _adjusted(self, sid: str, values: dict[str, dict]) -> dict[str, float]:
        return {uid: v["tr_c"] - self.units[sid][uid]["offset_c"] for uid, v in values.items()
                if self.units[sid][uid]["participate"] and not v["quality"]}

    def _interlock(self, sid: str, values: dict[str, dict] | None = None) -> str:
        c = self.bus.conditions(sid)
        if not c["online"]:
            return "热力站通讯中断"
        if c["ts2"] < MIN_SUPPLY_C:
            return f"二次供温 {c['ts2']:.1f}℃ 低于 {MIN_SUPPLY_C:.0f}℃，未在正常供热"
        if self.breaker is not None and self.breaker.is_tripped(sid):
            return "所在管网已熔断"
        if values is not None:
            part = [u for u in self.units[sid].values() if u["participate"]]
            ok = len(self._adjusted(sid, values))
            if ok < 2 or ok < MIN_VALID_RATIO * len(part):
                return f"热量表有效数据不足（{ok}/{len(part)}）"
        return ""

    def _pause(self, run: dict, reason: str, by: str = "system"):
        run.update(resume_status=run["status"], status="paused", pause_reason=reason)
        self.audit("balance_pause", by, run["station_id"], {"run_id": run["run_id"], "reason": reason}, "paused")

    # ================================================================ 时钟
    def tick(self, real_s: float):
        with self.lock:
            for sid, run in list(self.runs.items()):
                if run["status"] not in RUNNING or not run["speed"]:
                    continue
                acc = self._acc.get(sid, 0.0) + real_s * run["speed"] / 60.0
                n = min(int(acc), MAX_ADVANCE_PER_TICK)
                self._acc[sid] = acc - int(acc)
                if n:
                    self._advance(run, n)
                    self._save_run(run)
            self._last_prune += real_s
            if self._last_prune > 3600:
                self._prune()

    def _prune(self):
        self._last_prune = 0.0
        self.db.execute(delete(balance_samples).where(
            balance_samples.c.ts < now_local().replace(tzinfo=None) - timedelta(days=SAMPLE_KEEP_DAYS)))

    def _advance(self, run: dict, minutes: int):
        sid = run["station_id"]
        for _ in range(minutes):
            if run["status"] not in RUNNING:
                break
            self.bus.step(sid, 1.0)
            run["elapsed_min"] += 1
            due = ((run["status"] == "observing" and run["elapsed_min"] >= run["observe_min"])
                   or (run["status"] != "observing" and run["elapsed_min"] >= run["next_cycle_min"]))
            if due or run["elapsed_min"] % SAMPLE_MIN == 0:
                self._sample(run)
            if due:
                if run["status"] == "observing":
                    self._finish_observation(run)
                else:
                    self._cycle(run)

    def advance(self, sid: str, minutes: int | None = None) -> dict:
        """快进（仅仿真）：不给分钟数则快进到下一个事件（观察期结束或下一周期）。"""
        with self.lock:
            run = self._run(sid, *RUNNING)
            if minutes is None:
                target = run["observe_min"] if run["status"] == "observing" else run["next_cycle_min"]
                minutes = max(1, target - run["elapsed_min"])
            if not 1 <= minutes <= 24 * 60:
                raise BalanceError("BAD_REQUEST", "快进时长须在 1–1440 分钟")
            self._advance(run, int(minutes))
            self._save_run(run)
            return run

    # ================================================================ 过程控制
    def start(self, sid: str, user: str, speed: int | None = None, snapshot_id: str | None = None,
              force: bool = False) -> dict:
        with self.lock:
            sid = self._station(sid)
            if sid in self.runs:
                raise BalanceError("BAD_STATE", "该站已有进行中的平衡过程，请先停止")
            speed = self.default_speed if speed is None else speed
            if speed not in SPEEDS:
                raise BalanceError("BAD_REQUEST", f"仿真加速只支持 {SPEEDS}")
            part = [u for u in self.units[sid].values() if u["participate"]]
            if len(part) < 2:
                raise BalanceError("BAD_REQUEST", "参与调节的单元不足 2 个")
            reason = self._interlock(sid)
            if reason:
                raise BalanceError("INTERLOCK", f"不能开始：{reason}")
            snap = self._snapshot(sid, snapshot_id) if snapshot_id else None
            if snap and not force:
                self._require_similar(sid, snap)
            cfg = self.cfg(sid)
            run = {"run_id": f"BAL-{sid}-{uuid.uuid4().hex[:8]}", "station_id": sid, "status": "observing",
                   "started_at": now_local().isoformat(timespec="seconds"), "started_by": user, "elapsed_min": 0,
                   "cycle_no": 0, "observe_min": int(round(cfg.observe_h * 60)), "next_cycle_min": 0,
                   "worst_unit_id": None, "worst_manual": False, "ok_streak": 0, "bad_streak": 0, "prev_dev": {},
                   "speed": speed, "pause_reason": "", "pending_cycle": None, "source_snapshot_id": snapshot_id,
                   "settings_at_start": cfg.to_dict(), "stable_at_min": None, "last_ts2": None}
            self.buffer[sid].clear()
            self._acc[sid] = 0.0
            if snap:
                run.update(status="adjusting", observe_min=0, next_cycle_min=cfg.interval_min,
                           open_flow_tph=snap["open_flow_tph"])
                self._apply_valves(sid, snap, user)
                run["worst_unit_id"] = self._snapshot_worst(sid, snap)
                if run["worst_unit_id"]:
                    self._write(sid, run["worst_unit_id"], 100.0, user)
            else:
                for u in part:
                    self._write(sid, u["unit_id"], 100.0, user)
                run["open_flow_tph"] = round(self.bus.total_flow(sid), 2)
            self.runs[sid] = run
            self._sample(run)
            self._save_run(run)
            self.audit("balance_start", user, sid,
                       {"run_id": run["run_id"], "snapshot_id": snapshot_id, "settings": run["settings_at_start"]}, "ok")
            return run

    def pause(self, sid: str, user: str) -> dict:
        with self.lock:
            run = self._run(sid, *RUNNING)
            self._pause(run, f"{user} 手动暂停", user)
            self._save_run(run)
            return run

    def resume(self, sid: str, user: str) -> dict:
        with self.lock:
            run = self._run(sid, "paused")
            reason = self._interlock(sid)
            if reason:
                raise BalanceError("INTERLOCK", f"不能继续：{reason}")
            run.update(status=run.pop("resume_status", "adjusting"), pause_reason="")
            if run["status"] != "observing":
                run["next_cycle_min"] = max(run["next_cycle_min"], run["elapsed_min"] + 1)
            self._save_run(run)
            self.audit("balance_resume", user, sid, {"run_id": run["run_id"]}, "ok")
            return run

    def stop(self, sid: str, user: str, restore_full: bool = False) -> dict:
        with self.lock:
            run = self._run(sid)
            self._expire_pending(run)
            if restore_full:
                for u in self.units[sid].values():
                    if u["participate"]:
                        self._write(sid, u["unit_id"], 100.0, user)
            run.update(status="stopped", ended_at=now_local().isoformat(timespec="seconds"), stopped_by=user)
            self._save_run(run)
            del self.runs[sid]
            self.audit("balance_stop", user, sid, {"run_id": run["run_id"], "restore_full": restore_full}, "ok")
            return run

    def set_speed(self, sid: str, speed: int) -> dict:
        with self.lock:
            run = self._run(sid)
            if speed not in SPEEDS:
                raise BalanceError("BAD_REQUEST", f"仿真加速只支持 {SPEEDS}")
            run["speed"] = speed
            self._save_run(run)
            return run

    def set_worst(self, sid: str, unit_id: str, user: str) -> dict:
        with self.lock:
            run = self._run(sid)
            u = self.units[sid].get(unit_id)
            if u is None or not u["participate"]:
                raise BalanceError("BAD_REQUEST", "最不利点须是本站参与调节的单元")
            bad = self._values(sid, AVG_WINDOW_MIN)[unit_id]["quality"]
            if bad:
                raise BalanceError("BAD_REQUEST", f"该单元数据异常（{bad}），不能作为最不利点")
            run.update(worst_unit_id=unit_id, worst_manual=True)
            self._write(sid, unit_id, 100.0, user)
            self._save_run(run)
            self.audit("balance_worst", user, sid, {"run_id": run["run_id"], "unit_id": unit_id}, "ok")
            return run

    def update_settings(self, sid: str, values: dict, user: str) -> Settings:
        with self.lock:
            sid = self._station(sid)
            clean = validate(values)
            cfg = Settings(**{**self.cfg(sid).to_dict(), **clean})
            self.settings[sid] = cfg
            self.db.upsert(balance_settings, {"station_id": sid, **cfg.to_dict(), "updated_at": utcnow(),
                                              "updated_by": user[:32]})
            run = self.runs.get(sid)
            if run:
                if "observe_h" in clean and run["observe_min"]:
                    run["observe_min"] = max(int(round(cfg.observe_h * 60)), run["elapsed_min"] + 1)
                if "interval_min" in clean and run["next_cycle_min"]:
                    run["next_cycle_min"] = max(min(run["next_cycle_min"], run["elapsed_min"] + cfg.interval_min),
                                                run["elapsed_min"] + 1)
                self._save_run(run)
            self.audit("balance_settings", user, sid, clean, "ok")
            return cfg

    def update_unit(self, sid: str, unit_id: str, user: str, participate: bool | None = None,
                    offset_c: float | None = None, valve_pct: float | None = None) -> dict:
        with self.lock:
            sid = self._station(sid)
            u = self.units[sid].get(unit_id)
            if u is None:
                raise BalanceError("NOT_FOUND", f"{sid} 没有单元 {unit_id}")
            run = self.runs.get(sid)
            joined = u["participate"] if participate is None else participate
            if offset_c is not None and not -5.0 <= offset_c <= 5.0:
                raise BalanceError("BAD_REQUEST", "偏移须在 -5 到 5℃ 之间")
            if valve_pct is not None:
                if joined:
                    raise BalanceError("BAD_REQUEST", "参与调节的单元由系统控制开度；要手动设置请先设为不参与")
                if not 10.0 <= valve_pct <= 100.0:
                    raise BalanceError("BAD_REQUEST", "手动开度须在 10–100% 之间")
            if participate is False and run and run.get("worst_unit_id") == unit_id:
                raise BalanceError("BAD_STATE", "该单元是当前最不利点，请先改选最不利点")
            previous = (u["participate"], u["offset_c"])
            if participate is not None:
                u["participate"] = bool(participate)
            if offset_c is not None:
                u["offset_c"] = round(float(offset_c), 1)
            self._save_unit(sid, unit_id, user)
            if valve_pct is not None:
                self._write(sid, unit_id, valve_pct, user)
            if run:
                run["prev_dev"].pop(unit_id, None)
                run["ok_streak"] = 0
                if (u["participate"], u["offset_c"]) != previous:
                    self._leave_stable(run)
                self._save_run(run)
            self.audit("balance_unit", user, sid, {"unit_id": unit_id, "participate": participate,
                                                   "offset_c": offset_c, "valve_pct": valve_pct}, "ok")
            return u

    @staticmethod
    def _leave_stable(run: dict):
        """单元目标变了：稳态保持会让新目标永远不生效，退回调节。"""
        if run["status"] == "stable":
            run["status"] = "adjusting"
        elif run.get("resume_status") == "stable":
            run["resume_status"] = "adjusting"

    def set_offsets(self, sid: str, offsets: dict[str, float], user: str):
        """批量修改偏移（室温修正用；审计由调用方记一条汇总）。"""
        with self.lock:
            sid = self._station(sid)
            changed = {k: round(float(v), 1) for k, v in offsets.items()
                       if k in self.units[sid] and round(float(v), 1) != self.units[sid][k]["offset_c"]}
            if not changed:
                return
            for uid, value in changed.items():
                self.units[sid][uid]["offset_c"] = value
                self._save_unit(sid, uid, user)
            run = self.runs.get(sid)
            if run:
                self._expire_pending(run)
                run.update(ok_streak=0, prev_dev={})
                self._leave_stable(run)
                self._save_run(run)

    # ================================================================ 周期调节
    def _finish_observation(self, run: dict):
        sid = run["station_id"]
        values = self._values(sid, WORST_WINDOW_MIN)
        reason = self._interlock(sid, values)
        if reason:
            run["observe_min"] = run["elapsed_min"] + 30        # 继续观察，恢复后半小时内重新评定
            self._pause(run, reason)
            return
        adjusted = self._adjusted(sid, values)
        ratio = {k: values[k]["flow_tph"] / values[k]["design_flow_tph"] for k in adjusted}
        if not (run["worst_manual"] and run["worst_unit_id"] in adjusted):
            run.update(worst_unit_id=pick_worst(adjusted, ratio), worst_manual=False)
        _, std, max_dev, _ = statistics(adjusted)
        run.update(status="adjusting", initial_std_c=_round(std, 3), initial_max_dev_c=_round(max_dev, 3),
                   initial_room_std_c=self._room_std(sid))
        self._write(sid, run["worst_unit_id"], 100.0, "system")
        self._cycle(run)

    def _stale_worst(self, sid: str, worst: str | None, adjusted: dict[str, float]) -> dict | None:
        """有单元已全开仍明显低于最不利点时，锚点可能选错了（常见于改过偏移之后）：
        锚点固定全开关不下来，那个单元又追不上，会一直达不到稳态。只提示，是否改选由人决定。"""
        if worst not in adjusted:
            return None
        meta = self.units[sid]
        low = [k for k in adjusted if meta[k]["valve_pct"] >= 99.5 and adjusted[k] < adjusted[worst] - WORST_MARGIN_C]
        if not low:
            return None
        k = min(low, key=adjusted.get)
        return {"unit_id": k, "name": meta[k]["name"], "current": meta[worst]["name"],
                "gap_c": _round(adjusted[worst] - adjusted[k], 1)}

    def _room_std(self, sid: str) -> float | None:
        """仿真室温的离散度（现场单元没有室温测点，仅用于演示评估）。"""
        net = self.bus.net(sid)
        rooms = [net.units[u["unit_id"]].room for u in self.units[sid].values()
                 if u["participate"] and not net.units[u["unit_id"]].fault]
        _, std, _, _ = statistics({str(i): v for i, v in enumerate(rooms)})
        return _round(std, 3)

    def _expire_pending(self, run: dict):
        n = run.get("pending_cycle")
        if n is None:
            return
        rows = self.db.rows(balance_actions.select().where((balance_actions.c.run_id == run["run_id"])
                                                           & (balance_actions.c.cycle_no == n)))
        self.db.upsert(balance_actions, [{**r, "status": "expired"} for r in rows if r["status"] == "proposed"])
        self._set_cycle_state(run["run_id"], n, "expired")
        run["pending_cycle"] = None

    def _set_cycle_state(self, run_id: str, cycle_no: int, state: str):
        rows = self.db.rows(balance_cycles.select().where((balance_cycles.c.run_id == run_id)
                                                          & (balance_cycles.c.cycle_no == cycle_no)))
        self.db.upsert(balance_cycles, [{**r, "state": state} for r in rows])

    def _cycle(self, run: dict):
        sid, cfg = run["station_id"], self.cfg(run["station_id"])
        values = self._values(sid, AVG_WINDOW_MIN)
        cond = self.bus.conditions(sid)
        reason = self._interlock(sid, values)
        if reason:
            self._pause(run, reason)
            return
        self._expire_pending(run)
        run["next_cycle_min"] = run["elapsed_min"] + cfg.interval_min
        run["cycle_no"] += 1
        adjusted = self._adjusted(sid, values)
        mean, std, max_dev, dev = statistics(adjusted)
        worst = run["worst_unit_id"]
        if worst not in adjusted:                       # 最不利点失效（离线、堵塞）：按现数据改选并记录
            ratio = {k: values[k]["flow_tph"] / values[k]["design_flow_tph"] for k in adjusted}
            run.update(worst_unit_id=pick_worst(adjusted, ratio), worst_manual=False)
        note = f"原最不利点数据异常，改选 {self.units[sid][run['worst_unit_id']]['name']}" if worst not in adjusted else ""
        worst = run["worst_unit_id"]

        jumped = run["last_ts2"] is not None and abs(cond["ts2"] - run["last_ts2"]) > TS2_JUMP_C
        run["last_ts2"] = cond["ts2"]
        if not jumped:
            run["ok_streak"] = run["ok_streak"] + 1 if std <= cfg.std_target_c else 0
            run["bad_streak"] = run["bad_streak"] + 1 if std > cfg.std_target_c * STABLE_HYSTERESIS else 0
            if run["status"] == "stable" and run["bad_streak"] >= 2:
                run.update(status="adjusting", ok_streak=0)
                note = note or "回温离散度超出目标，重新进入调节"

        actions, frozen = [], []
        for uid, unit in self.units[sid].items():
            if not unit["participate"]:
                continue
            v, cur = values[uid], unit["valve_pct"]
            new, kind, why = cur, "hold", ""
            if v["tr_c"] is not None and v["tr_c"] < FREEZE_TR and cond["tout"] < FREEZE_TOUT:
                # 防冻优先于数据异常判定：堵塞单元的低回温正是要处置的情况
                new, kind = 100.0, "open" if cur < 100 else "excluded" if v["quality"] else "hold"
                why = f"冻结风险：回温仅 {v['tr_c']:.1f}℃，保持全开，请现场检查"
                frozen.append(unit["name"])
            elif v["quality"]:
                kind, why = "excluded", f"{v['quality']}，阀位保持"
            elif uid == worst:
                new, kind, why = 100.0, "anchor", "最不利点，固定全开"
            elif jumped:
                why = "二次供温突变，等待稳定"
            elif run["status"] == "stable":
                why = "稳态保持"
            else:
                new, kind, why = decide(dev[uid], run["prev_dev"].get(uid), cur, cfg)
            actions.append({"run_id": run["run_id"], "cycle_no": run["cycle_no"], "unit_id": uid,
                            "t_min": run["elapsed_min"], "tr_c": _round(v["tr_c"]), "offset_c": unit["offset_c"],
                            "dev_c": _round(dev.get(uid), 3), "valve_from": cur, "valve_to": new,
                            "flow_tph": _round(v["flow_tph"], 3), "action": kind, "reason": why[:128], "status": "executed"})
        run["prev_dev"] = {k: round(d, 3) for k, d in dev.items()}

        # 仅看标准差会掩盖个别单元离目标还远（偏移单元尤其明显）：还能调的单元都须在目标范围内
        off_target = any(a["action"] in ("open", "close", "hold") and abs(a["dev_c"] or 0) > cfg.std_target_c
                         and not (a["dev_c"] < 0 and a["valve_from"] >= 99.5)
                         and not (a["dev_c"] > 0 and a["valve_from"] <= cfg.min_open_pct + 0.5) for a in actions)
        became_stable = (not jumped and not off_target and run["status"] == "adjusting"
                         and run["ok_streak"] >= cfg.stable_cycles
                         and max((abs(a["valve_to"] - a["valve_from"]) for a in actions if a["action"] in ("open", "close")),
                                 default=0.0) <= STABLE_MAX_MOVE_PCT)
        if became_stable:                                 # 本周期不再动阀，使记录的开度与流量、回温一致
            run.update(status="stable", stable_at_min=run["elapsed_min"])
            for a in actions:
                if a["action"] in ("open", "close"):
                    a.update(valve_to=a["valve_from"], action="hold", reason="达到稳态，保持当前开度")

        changes = [a for a in actions if a["valve_to"] != a["valve_from"]]
        state = "skipped" if jumped else "executed"
        if cfg.mode == "advisory" and changes:
            for a in changes:
                a["status"] = "proposed"
            run["pending_cycle"], state = run["cycle_no"], "proposed"
        else:
            for a in changes:
                self._write(sid, a["unit_id"], a["valve_to"], "system")

        if frozen:
            note = f"冻结风险：{'、'.join(frozen)} 回温过低，请现场检查" + (f"；{note}" if note else "")
        if not note:                                    # 全开仍明显低于最不利点的单元：提示人工改选
            stale = self._stale_worst(sid, worst, adjusted)
            if stale:
                note = f"{stale['name']} 全开仍比最不利点低 {WORST_MARGIN_C}℃ 以上，建议核查或改选"
        self.db.upsert(balance_cycles, {
            "run_id": run["run_id"], "cycle_no": run["cycle_no"], "t_min": run["elapsed_min"], "ts": self._ts(run),
            "phase": run["status"], "n_valid": len(adjusted),
            "n_excluded": sum(a["action"] == "excluded" for a in actions), "mean_c": _round(mean, 3),
            "std_c": _round(std, 3), "max_dev_c": _round(max_dev, 3), "total_flow_tph": _round(self.bus.total_flow(sid)),
            "ts2_c": _round(cond["ts2"]), "tout_c": _round(cond["tout"]),
            "n_open": sum(a["valve_to"] > a["valve_from"] for a in actions),
            "n_close": sum(a["valve_to"] < a["valve_from"] for a in actions), "state": state, "note": note[:255]})
        self.db.upsert(balance_actions, actions)
        if changes:
            self.audit("balance_adjust", "二网平衡（自动）", sid,
                       {"run_id": run["run_id"], "cycle": run["cycle_no"], "std_c": _round(std),
                        "open": sum(a["valve_to"] > a["valve_from"] for a in changes),
                        "close": sum(a["valve_to"] < a["valve_from"] for a in changes)},
                       "proposed" if state == "proposed" else "executed")
        if became_stable:
            self._save_snapshot(run, "system", "首次达到稳态，自动记录")

    def confirm_cycle(self, sid: str, cycle_no: int, apply: bool, user: str) -> dict:
        with self.lock:
            run = self._run(sid)
            if run.get("pending_cycle") != cycle_no:
                raise BalanceError("BAD_STATE", "这一周期的建议已处理或已过期，请刷新")
            if apply:
                reason = self._interlock(sid)
                if reason:
                    raise BalanceError("INTERLOCK", f"不能下发：{reason}")
            rows = self.db.rows(balance_actions.select().where((balance_actions.c.run_id == run["run_id"])
                                                               & (balance_actions.c.cycle_no == cycle_no)))
            todo = [r for r in rows if r["status"] == "proposed"]
            if apply:
                for r in todo:
                    if self.units[sid][r["unit_id"]]["participate"]:
                        self._write(sid, r["unit_id"], r["valve_to"], user)
            status = "executed" if apply else "rejected"
            self.db.upsert(balance_actions, [{**r, "status": status} for r in todo])
            self._set_cycle_state(run["run_id"], cycle_no, status)
            run["pending_cycle"] = None
            self._save_run(run)
            self.audit("balance_confirm", user, sid, {"run_id": run["run_id"], "cycle": cycle_no, "n": len(todo)}, status)
            return run

    # ================================================================ 稳态记录
    def _save_snapshot(self, run: dict, by: str, note: str) -> str:
        sid = run["station_id"]
        values = self._values(sid, AVG_WINDOW_MIN)
        cond = self.bus.conditions(sid)
        _, std, _, _ = statistics(self._adjusted(sid, values))
        snap_id = f"SNAP-{sid}-{uuid.uuid4().hex[:8]}"
        self.db.upsert(balance_snapshots, {
            "snapshot_id": snap_id, "station_id": sid, "run_id": run["run_id"],
            "created_at": now_local().isoformat(timespec="seconds"), "created_by": by[:32],
            "total_flow_tph": _round(self.bus.total_flow(sid)), "open_flow_tph": run.get("open_flow_tph"),
            "ts2_c": _round(cond["ts2"]), "tout_c": _round(cond["tout"]), "pump_freq": _round(cond["pump_freq"]),
            "std_c": _round(std, 3), "worst_unit_id": run.get("worst_unit_id"),
            "interval_min": self.cfg(sid).interval_min, "note": note[:128]})
        self.db.upsert(balance_snapshot_units, [{
            "snapshot_id": snap_id, "unit_id": uid, "valve_pct": u["valve_pct"],
            "flow_tph": _round(values[uid]["flow_tph"], 3), "tr_c": _round(values[uid]["tr_c"]),
            "offset_c": u["offset_c"], "participate": u["participate"]} for uid, u in self.units[sid].items()])
        return snap_id

    def record_snapshot(self, sid: str, user: str, note: str = "") -> str:
        with self.lock:
            run = self._run(sid)
            if run["status"] == "observing":
                raise BalanceError("BAD_STATE", "观察期阀门全开，没有可记录的平衡开度")
            snap_id = self._save_snapshot(run, user, note or "人工记录")
            self.audit("balance_snapshot", user, sid, {"snapshot_id": snap_id}, "ok")
            return snap_id

    def _snapshot(self, sid: str, snapshot_id: str) -> dict:
        rows = self.db.rows(balance_snapshots.select().where((balance_snapshots.c.snapshot_id == snapshot_id)
                                                             & (balance_snapshots.c.station_id == sid)))
        if not rows:
            raise BalanceError("NOT_FOUND", f"{sid} 没有稳态记录 {snapshot_id}")
        units = self.db.rows(balance_snapshot_units.select().where(balance_snapshot_units.c.snapshot_id == snapshot_id)
                             .order_by(balance_snapshot_units.c.unit_id))
        return {**rows[0], "units": units}

    def similarity(self, sid: str, snap: dict) -> dict:
        part = [u["valve_pct"] for u in self.units[sid].values() if u["participate"]]
        near_open = bool(part) and sum(part) / len(part) >= 95
        use_open = near_open and snap.get("open_flow_tph")
        ref = snap["open_flow_tph"] if use_open else snap["total_flow_tph"]
        cur = self.bus.total_flow(sid)
        diff = (cur - ref) / ref * 100 if ref else 100.0
        return {"current_flow_tph": round(cur, 2), "ref_flow_tph": ref, "ref_kind": "全开流量" if use_open else "稳态流量",
                "diff_pct": round(diff, 1), "similar": abs(diff) <= SIMILAR_PCT, "tolerance_pct": SIMILAR_PCT}

    def _require_similar(self, sid: str, snap: dict):
        s = self.similarity(sid, snap)
        if not s["similar"]:
            raise BalanceError("FLOW_MISMATCH", f"当前二次流量 {s['current_flow_tph']} t/h 与记录的{s['ref_kind']} "
                                                f"{s['ref_flow_tph']} t/h 相差 {s['diff_pct']:+.1f}%，超过 ±{SIMILAR_PCT:.0f}%")

    def _apply_valves(self, sid: str, snap: dict, user: str):
        for r in snap["units"]:
            u = self.units[sid].get(r["unit_id"])
            if u is not None and u["participate"] and r["participate"]:
                self._write(sid, r["unit_id"], r["valve_pct"], user)

    def _snapshot_worst(self, sid: str, snap: dict) -> str | None:
        u = self.units[sid].get(snap.get("worst_unit_id") or "")
        return u["unit_id"] if u and u["participate"] else None

    def apply_snapshot(self, sid: str, snapshot_id: str, user: str, force: bool = False,
                       speed: int | None = None) -> dict:
        with self.lock:
            sid = self._station(sid)
            if sid not in self.runs:
                return self.start(sid, user, speed=speed, snapshot_id=snapshot_id, force=force)
            run = self._run(sid, "observing", "adjusting", "stable")
            snap = self._snapshot(sid, snapshot_id)
            if not force:
                self._require_similar(sid, snap)
            self._expire_pending(run)
            self._apply_valves(sid, snap, user)
            worst = self._snapshot_worst(sid, snap) or run.get("worst_unit_id")
            if worst:
                self._write(sid, worst, 100.0, user)
            run.update(status="adjusting", worst_unit_id=worst, ok_streak=0, bad_streak=0, prev_dev={},
                       source_snapshot_id=snapshot_id, observe_min=0 if run["status"] == "observing" else run["observe_min"],
                       next_cycle_min=run["elapsed_min"] + self.cfg(sid).interval_min)
            run["open_flow_tph"] = run.get("open_flow_tph") or snap["open_flow_tph"]
            self._save_run(run)
            self.audit("balance_apply", user, sid, {"run_id": run["run_id"], "snapshot_id": snapshot_id, "force": force}, "ok")
            return run

    def snapshots(self, sid: str, limit: int = 30) -> list[dict]:
        with self.lock:
            sid = self._station(sid)
            rows = self.db.rows(balance_snapshots.select().where(balance_snapshots.c.station_id == sid)
                                .order_by(balance_snapshots.c.created_at.desc()).limit(limit))
            out = []
            for r in rows:
                snap = self._snapshot(sid, r["snapshot_id"])
                for u in snap["units"]:
                    u["name"] = self.units[sid].get(u["unit_id"], {}).get("name", u["unit_id"])
                out.append({**snap, "similarity": self.similarity(sid, snap)})
            return out

    # ================================================================ 查询视图
    def _current(self, sid: str) -> dict[str, dict]:
        """展示用读数：进行中的过程取最近均值；未启动时按当前阀位取稳态。"""
        if sid not in self.runs:
            self.bus.settle(sid)
            return self._evaluate_readings(sid, [self.bus.read(sid)], self.bus.net(sid))
        return self._values(sid, AVG_WINDOW_MIN)

    def _public_run(self, run: dict | None) -> dict | None:
        if run is None:
            return None
        out = {k: v for k, v in run.items() if k != "prev_dev"}
        out["virtual_ts"] = self._ts(run).isoformat(timespec="seconds")
        return out

    def overview(self, station_ids: list[str]) -> list[dict]:
        with self.lock:
            out = []
            for sid in station_ids if self.simulated else []:
                if not self.units.get(sid):
                    continue
                run = self.runs.get(sid)
                _, std, _, _ = statistics(self._adjusted(sid, self._current(sid)))
                out.append({"station_id": sid, "name": STATION_BY_ID[sid].name, "n_units": len(self.units[sid]),
                            "n_participating": sum(u["participate"] for u in self.units[sid].values()),
                            "status": run["status"] if run else "idle", "std_c": _round(std),
                            "std_target_c": self.cfg(sid).std_target_c, "cycle_no": run["cycle_no"] if run else None,
                            "elapsed_min": run["elapsed_min"] if run else None})
            return out

    def state(self, sid: str) -> dict:
        with self.lock:
            sid = self._station(sid)
            run, cfg = self.runs.get(sid), self.cfg(sid)
            values = self._current(sid)
            adjusted = self._adjusted(sid, values)
            mean, std, max_dev, dev = statistics(adjusted)
            net = self.bus.net(sid)
            cond = self.bus.conditions(sid)
            last_actions, last_cycle = {}, None
            if run and run["cycle_no"]:
                last_cycle = self.db.rows(balance_cycles.select().where(
                    (balance_cycles.c.run_id == run["run_id"]) & (balance_cycles.c.cycle_no == run["cycle_no"])))
                last_cycle = last_cycle[0] if last_cycle else None
                for a in self.db.rows(balance_actions.select().where(
                        (balance_actions.c.run_id == run["run_id"]) & (balance_actions.c.cycle_no == run["cycle_no"]))):
                    last_actions[a["unit_id"]] = a
            units = []
            for uid, u in self.units[sid].items():
                v, a = values[uid], last_actions.get(uid)
                units.append({
                    "unit_id": uid, "name": u["name"], "building_id": u["building_id"], "area_m2": u["area_m2"],
                    "households": u["households"], "participate": u["participate"], "offset_c": u["offset_c"],
                    "valve_pct": u["valve_pct"], "tg_c": _round(v["tg_c"]), "tr_c": _round(v["tr_c"]),
                    "flow_tph": _round(v["flow_tph"], 2), "heat_kw": _round(v["heat_kw"], 1),
                    "design_flow_tph": _round(v["design_flow_tph"], 2), "quality": v["quality"],
                    "dev_c": _round(dev.get(uid)), "target_c": _round(mean + u["offset_c"]) if mean is not None else None,
                    "is_worst": bool(run and run.get("worst_unit_id") == uid),
                    "room_sim_c": _round(net.units[uid].room, 1),
                    "last_action": {k: a[k] for k in ("action", "reason", "valve_from", "valve_to", "status", "t_min")} if a else None})
            worst = next((u for u in units if u["is_worst"]), None)
            return {
                "station_id": sid, "name": STATION_BY_ID[sid].name, "simulated": self.simulated,
                "status": run["status"] if run else "idle", "status_text": STATUS_TEXT[run["status"] if run else "idle"],
                "conditions": {"online": cond["online"], "ts2_c": _round(cond["ts2"], 1), "tout_c": _round(cond["tout"], 1),
                               "pump_freq": _round(cond["pump_freq"], 1)},
                "settings": cfg.to_dict(), "ranges": RANGES, "run": self._public_run(run), "units": units,
                "summary": {"mean_c": _round(mean), "std_c": _round(std, 3), "max_dev_c": _round(max_dev),
                            "std_target_c": cfg.std_target_c, "n_units": len(units),
                            "n_participating": sum(u["participate"] for u in units), "n_valid": len(adjusted),
                            "total_flow_tph": _round(self.bus.total_flow(sid), 1),
                            "open_flow_tph": run.get("open_flow_tph") if run else None,
                            "room_std_sim_c": self._room_std(sid), "worst": worst and
                            {"unit_id": worst["unit_id"], "name": worst["name"], "tr_c": worst["tr_c"]}},
                "last_cycle": last_cycle,
                "suggest_worst": (self._stale_worst(sid, worst and worst["unit_id"], adjusted)
                                  if run and run["status"] in ("adjusting", "stable") else None),
                "pending": ([{**a, "name": self.units[sid][k]["name"]} for k, a in last_actions.items()
                             if a["status"] == "proposed"] if run and run.get("pending_cycle") else [])}

    def runs_of(self, sid: str, limit: int = 20) -> list[dict]:
        with self.lock:
            sid = self._station(sid)
            rows = self.db.rows(select(balance_runs.c.data).where(balance_runs.c.station_id == sid)
                                .order_by(balance_runs.c.started_at.desc(), balance_runs.c.updated_at.desc()).limit(limit))
            return [self._public_run(r["data"]) for r in rows]

    def _find_run(self, sid: str, run_id: str | None) -> dict | None:
        if run_id is None:
            run = self.runs.get(sid)
            if run:
                return run
            latest = self.runs_of(sid, 1)
            return latest[0] if latest else None
        rows = self.db.rows(select(balance_runs.c.data).where((balance_runs.c.run_id == run_id)
                                                              & (balance_runs.c.station_id == sid)))
        if not rows:
            raise BalanceError("NOT_FOUND", f"{sid} 没有过程 {run_id}")
        return rows[0]["data"]

    def history(self, sid: str, run_id: str | None = None, max_points: int = 400) -> dict:
        """调节过程数据：单元时间序列（回温、开度）、各周期全站指标、各周期逐单元动作（用于回放和热力图）。"""
        with self.lock:
            sid = self._station(sid)
            run = self._find_run(sid, run_id)
            names = {uid: u["name"] for uid, u in self.units[sid].items()}
            if run is None:
                return {"run": None, "t": [], "mean": [], "std": [], "units": [], "cycles": []}
            rid = run["run_id"]
            rows = self.db.rows(balance_samples.select().where(balance_samples.c.run_id == rid)
                                .order_by(balance_samples.c.t_min, balance_samples.c.unit_id))
            t = sorted({r["t_min"] for r in rows})
            if len(t) > max_points:                              # 长时间运行时抽稀，保留最后一点
                thin = t[::-(-len(t) // max_points)]
                t = thin if thin[-1] == t[-1] else [*thin, t[-1]]
            at = {(r["t_min"], r["unit_id"]): r for r in rows}
            net = self.bus.net(sid)

            def usable(r: dict | None, uid: str) -> bool:
                return bool(r) and not check_reading(r["quality"] == "good", r["tg_c"], r["tr_c"], r["flow_tph"],
                                                     net.units[uid].design_flow)

            # 偏移会中途修改（室温修正），历史必须按当时生效的值计算：取自各周期的动作记录
            logged = self.db.rows(balance_actions.select().where(balance_actions.c.run_id == rid)
                                  .order_by(balance_actions.c.cycle_no))
            past: dict[str, list[tuple[int, float]]] = {}
            for a in logged:
                past.setdefault(a["unit_id"], []).append((a["t_min"], a["offset_c"]))

            def offsets_over_time(uid: str) -> list[float]:
                steps = past.get(uid)
                if not steps:                                    # 观察期内或不参与的单元：没有记录，用当前值
                    return [self.units[sid][uid]["offset_c"]] * len(t)
                out, i = [], 0
                for x in t:
                    while i + 1 < len(steps) and steps[i + 1][0] <= x:
                        i += 1
                    out.append(steps[i][1])
                return out

            offs = {uid: offsets_over_time(uid) for uid in names}
            stats = [statistics({uid: at[(x, uid)]["tr_c"] - offs[uid][i] for uid in names
                                 if self.units[sid][uid]["participate"] and usable(at.get((x, uid)), uid)})
                     for i, x in enumerate(t)]
            bad = {uid for uid in names if t and not usable(at.get((t[-1], uid)), uid)}      # 最新读数异常的单元
            units = [{"unit_id": uid, "name": names[uid], "worst": uid == run.get("worst_unit_id"), "abnormal": uid in bad,
                      "participate": self.units[sid][uid]["participate"], "offset": offs[uid],
                      "tr": [(at.get((x, uid)) or {}).get("tr_c") for x in t],
                      "valve": [(at.get((x, uid)) or {}).get("valve_pct") for x in t]} for uid in names]
            cycles = self.db.rows(balance_cycles.select().where(balance_cycles.c.run_id == rid)
                                  .order_by(balance_cycles.c.cycle_no))
            actions: dict[int, dict] = {}
            for a in logged:
                actions.setdefault(a["cycle_no"], {})[a["unit_id"]] = {
                    k: a[k] for k in ("tr_c", "dev_c", "valve_from", "valve_to", "action", "reason", "status")}
            for c in cycles:
                c["actions"] = actions.get(c["cycle_no"], {})
            return {"run": self._public_run(run), "t": t, "mean": [_round(x[0]) for x in stats],
                    "std": [_round(x[1], 3) for x in stats], "units": units, "cycles": cycles}

    def action_log(self, sid: str, run_id: str | None = None, changes_only: bool = True, limit: int = 300) -> list[dict]:
        with self.lock:
            sid = self._station(sid)
            run = self._find_run(sid, run_id)
            if run is None:
                return []
            stmt = balance_actions.select().where(balance_actions.c.run_id == run["run_id"])
            if changes_only:
                stmt = stmt.where(balance_actions.c.valve_to != balance_actions.c.valve_from)
            rows = self.db.rows(stmt.order_by(balance_actions.c.cycle_no.desc(), balance_actions.c.unit_id).limit(limit))
            return [{**r, "name": self.units[sid].get(r["unit_id"], {}).get("name", r["unit_id"])} for r in rows]
