"""二网平衡的室温抽样：批次记录、偏移建议与应用、批次间对比（docs/二网平衡设计.md 第 9 节）。"""
from __future__ import annotations

import random
import statistics as st
import uuid

from sqlalchemy import delete

from ..db import (balance_room_readings, balance_room_surveys, balance_room_units, balance_unit_signatures, utcnow)
from ..sim.history import now_local
from .balance import BalanceError, BalanceService
from .balance_room_algo import DEFAULT_SIGMA_W, OFFSET_LIMIT, offsets_for, signature, summarize

MAX_READINGS = 3000
ROOM_RANGE = (5.0, 35.0)
MIN_HOUSEHOLDS = 3           # 每单元少于这一户数时提示
MIN_COVERAGE = 0.7
MIN_PAIRED_HOUSEHOLDS = 10   # 配对太少时前后对比没有意义，不给数字
MIN_PAIRED_UNITS = 5
SETTLE_MIN = 24 * 60         # 达稳态后至少这么久，室温才算跟上
WEATHER_GAP_C = 3.0
SIM_SENSOR_SIGMA = 0.2
SIM_DOORS = [f"{floor}0{door}" for floor in range(1, 7) for door in (1, 2)]


def _r(v, n=2):
    return None if v is None else round(float(v), n)


class RoomService:
    def __init__(self, balance: BalanceService):
        self.balance, self.db, self.lock = balance, balance.db, balance.lock

    # ================================================================ 录入
    def add(self, sid: str, user: str, readings: list[dict], note: str = "", source: str = "manual") -> str:
        with self.lock:
            sid = self.balance._station(sid)
            units = self.balance.units[sid]
            if not 1 <= len(readings) <= MAX_READINGS:
                raise BalanceError("BAD_REQUEST", f"一批抽样须有 1–{MAX_READINGS} 条读数")
            rows: dict[tuple[str, str], float] = {}
            for x in readings:
                uid, door, room = x["unit_id"], str(x["household"]).strip(), float(x["room_c"])
                if uid not in units:
                    raise BalanceError("BAD_REQUEST", f"{sid} 没有单元 {uid}")
                if not door or len(door) > 16:
                    raise BalanceError("BAD_REQUEST", "户号须为 1–16 个字符")
                if not ROOM_RANGE[0] <= room <= ROOM_RANGE[1]:
                    raise BalanceError("BAD_REQUEST", f"{units[uid]['name']} {door} 室温 {room}℃ 超出 {ROOM_RANGE[0]:.0f}–{ROOM_RANGE[1]:.0f}℃")
                if (uid, door) in rows:
                    raise BalanceError("BAD_REQUEST", f"{units[uid]['name']} {door} 重复录入")
                rows[(uid, door)] = round(room, 2)
            values = self.balance._current(sid)              # 抽样时刻的单元工况，与室温配对
            cond = self.balance.bus.conditions(sid)
            run = self.balance.runs.get(sid)
            survey_id = f"RT-{sid}-{uuid.uuid4().hex[:8]}"
            self.db.upsert(balance_room_surveys, {
                "survey_id": survey_id, "station_id": sid, "created_at": now_local().isoformat(timespec="milliseconds"),
                "created_by": user[:32], "ts2_c": _r(cond["ts2"]), "tout_c": _r(cond["tout"]),
                "run_id": run["run_id"] if run else None, "elapsed_min": run["elapsed_min"] if run else None,
                "run_status": run["status"] if run else "idle",
                "stable_min": (run["elapsed_min"] - run["stable_at_min"]) if run and run["status"] == "stable" else None,
                "source": source, "note": note[:128]})
            self.db.upsert(balance_room_units, [{
                "survey_id": survey_id, "unit_id": uid, "tg_c": _r(values[uid]["tg_c"], 3), "tr_c": _r(values[uid]["tr_c"], 3),
                "valve_pct": u["valve_pct"], "offset_c": u["offset_c"], "participate": u["participate"],
                "quality": values[uid]["quality"][:64]} for uid, u in units.items()])
            self.db.upsert(balance_room_readings, [
                {"survey_id": survey_id, "unit_id": uid, "household": door, "room_c": room} for (uid, door), room in rows.items()])
            self.balance.audit("balance_room_survey", user, sid, {"survey_id": survey_id, "n": len(rows), "source": source}, "ok")
            return survey_id

    def simulate(self, sid: str, user: str, households: int = 3, coverage: float = 1.0) -> str:
        """仿真抽样：单元真实室温 + 固定的住户差异（σ=1.2℃）+ 测量噪声。同一户在各批次里差异相同。"""
        with self.lock:
            sid = self.balance._station(sid)
            if not 1 <= households <= len(SIM_DOORS):
                raise BalanceError("BAD_REQUEST", f"每单元抽样户数须在 1–{len(SIM_DOORS)}")
            if not 0.1 <= coverage <= 1.0:
                raise BalanceError("BAD_REQUEST", "覆盖比例须在 0.1–1 之间")
            if sid not in self.balance.runs:
                self.balance.bus.settle(sid)
            net = self.balance.bus.net(sid)
            noise = random.Random(uuid.uuid4().int)
            readings = []
            for uid in self.balance.units[sid]:
                if random.Random(f"cover-{uid}").random() >= coverage:
                    continue
                doors = SIM_DOORS[:]
                random.Random(f"doors-{uid}").shuffle(doors)
                for door in doors[:households]:
                    habit = random.Random(f"habit-{uid}-{door}").gauss(0, DEFAULT_SIGMA_W)
                    room = net.units[uid].room + habit + noise.gauss(0, SIM_SENSOR_SIGMA)
                    readings.append({"unit_id": uid, "household": door,
                                     "room_c": round(min(max(room, ROOM_RANGE[0]), ROOM_RANGE[1]), 1)})
            return self.add(sid, user, readings, f"仿真抽样，每单元 {households} 户", "simulated")

    def delete(self, sid: str, user: str, survey_id: str):
        with self.lock:
            self._survey(sid, survey_id)
            for t in (balance_room_readings, balance_room_units, balance_room_surveys, balance_unit_signatures):
                self.db.execute(delete(t).where(t.c.survey_id == survey_id))
            self.balance.audit("balance_room_delete", user, sid, {"survey_id": survey_id}, "ok")

    # ================================================================ 查询
    def _survey(self, sid: str, survey_id: str) -> dict:
        sid = self.balance._station(sid)
        rows = self.db.rows(balance_room_surveys.select().where((balance_room_surveys.c.survey_id == survey_id)
                                                                & (balance_room_surveys.c.station_id == sid)))
        if not rows:
            raise BalanceError("NOT_FOUND", f"{sid} 没有室温抽样批次 {survey_id}")
        return rows[0]

    def _load(self, survey_id: str) -> tuple[dict[str, dict], dict[str, dict[str, float]]]:
        units = {r["unit_id"]: r for r in self.db.rows(
            balance_room_units.select().where(balance_room_units.c.survey_id == survey_id))}
        readings: dict[str, dict[str, float]] = {}
        for r in self.db.rows(balance_room_readings.select().where(balance_room_readings.c.survey_id == survey_id)
                              .order_by(balance_room_readings.c.unit_id, balance_room_readings.c.household)):
            readings.setdefault(r["unit_id"], {})[r["household"]] = r["room_c"]
        return units, readings

    @staticmethod
    def _usable(units: dict, readings: dict) -> dict[str, list[float]]:
        """参与调节且热量表正常的单元：堵塞单元的室温很低，不能让它拉偏全站目标。"""
        return {k: list(v.values()) for k, v in readings.items()
                if k in units and units[k]["participate"] and not units[k]["quality"]}

    def _stats(self, sid: str, survey: dict, units: dict, readings: dict) -> dict:
        usable = self._usable(units, readings)
        s = summarize(usable)
        part = [k for k, u in units.items() if u["participate"] and not u["quality"]]
        return {**{k: (_r(v, 3) if isinstance(v, float) else v) for k, v in s.items() if k != "units"},
                "coverage": _r(len(usable) / len(part), 3) if part else 0.0,
                "excluded": [self.balance.units[sid][k]["name"] for k in readings if k not in usable]}

    @staticmethod
    def _paired(old: tuple, new: tuple) -> dict | None:
        """两批里都测到的同一户做配对比较：住户习惯在差值里抵消。"""
        common = {(u, d) for u, v in new[1].items() for d in v} & {(u, d) for u, v in old[1].items() for d in v}
        common = {(u, d) for u, d in common if new[0][u]["participate"] and not new[0][u]["quality"]}
        if len(common) < MIN_PAIRED_HOUSEHOLDS:
            return None
        diff = [new[1][u][d] - old[1][u][d] for u, d in common]
        by_unit: dict[str, list[str]] = {}
        for u, d in common:
            by_unit.setdefault(u, []).append(d)
        if len(by_unit) < MIN_PAIRED_UNITS:
            return None
        std = lambda src: st.stdev(st.fmean(src[1][u][d] for d in doors) for u, doors in by_unit.items())
        return {"n_households": len(common), "n_units": len(by_unit), "mean_change": _r(st.fmean(diff)),
                "se_change": _r(st.stdev(diff) / len(diff) ** 0.5), "unit_std_before": _r(std(old)),
                "unit_std_after": _r(std(new))}

    def surveys(self, sid: str, limit: int = 20) -> dict:
        with self.lock:
            sid = self.balance._station(sid)
            rows = self.db.rows(balance_room_surveys.select().where(balance_room_surveys.c.station_id == sid)
                                .order_by(balance_room_surveys.c.created_at.desc(), balance_room_surveys.c.survey_id)
                                .limit(limit + 1))
            data = [self._load(r["survey_id"]) for r in rows]
            out = []
            for i, r in enumerate(rows[:limit]):
                paired = None
                if i + 1 < len(rows):
                    paired = self._paired(data[i + 1], data[i])
                    if paired:
                        paired["tout_gap"] = _r(r["tout_c"] - rows[i + 1]["tout_c"], 1)
                        paired["weather_differs"] = abs(paired["tout_gap"]) > WEATHER_GAP_C
                out.append({**r, "stats": self._stats(sid, r, *data[i]), "paired": paired})
            sig = self.db.rows(balance_unit_signatures.select().where(balance_unit_signatures.c.station_id == sid))
            return {"surveys": out, "n_signatures": len(sig), "simulated": self.balance.simulated}

    def detail(self, sid: str, survey_id: str) -> dict:
        with self.lock:
            survey = self._survey(sid, survey_id)
            units, readings = self._load(survey_id)
            s = summarize(self._usable(units, readings))
            rows = []
            for uid, u in self.balance.units[sid].items():
                est = s["units"].get(uid)
                if uid not in readings:
                    continue
                rows.append({"unit_id": uid, "name": u["name"], "readings": readings[uid], "used": est is not None,
                             "quality": units.get(uid, {}).get("quality", ""), "n": len(readings[uid]),
                             "mean_c": _r(st.fmean(readings[uid].values())), "est_c": _r(est and est["est"]),
                             "se_c": _r(est and est["se"]), "lam": _r(est and est["lam"])})
            return {**survey, "stats": self._stats(sid, survey, units, readings), "units": rows}

    # ================================================================ 偏移建议
    def _signatures_from(self, survey: dict, units: dict, readings: dict) -> tuple[dict[str, tuple[float, int]], dict, dict]:
        s = summarize(self._usable(units, readings))
        sigs, skipped = {}, {}
        for uid, est in s["units"].items():
            u = units[uid]
            r = signature(u["tg_c"], u["tr_c"], est["est"], survey["tout_c"])
            if r is None:
                skipped[uid] = "供温、回温、室温读数关系异常"
            else:
                sigs[uid] = (r, est["n"])
        return sigs, skipped, s

    def suggest(self, sid: str, survey_id: str | None = None, fraction: float = 0.6) -> dict:
        """survey_id 为空时用已采用的热特征按当前工况换算（天气变化后无需重新测室温）。"""
        if not 0.1 <= fraction <= 1.0:
            raise BalanceError("BAD_REQUEST", "应用比例须在 0.1–1 之间")
        with self.lock:
            sid = self.balance._station(sid)
            warnings: list[str] = []
            stats = None
            if survey_id:
                survey = self._survey(sid, survey_id)
                units, readings = self._load(survey_id)
                sigs, skipped, stats = self._signatures_from(survey, units, readings)
            else:
                saved = self.db.rows(balance_unit_signatures.select().where(balance_unit_signatures.c.station_id == sid))
                if not saved:
                    raise BalanceError("NOT_FOUND", "还没有采用过任何抽样批次，没有可换算的单元热特征")
                sigs, skipped, survey = {x["unit_id"]: (x["r"], x["n_households"]) for x in saved}, {}, None
                newest = max(saved, key=lambda x: x["updated_at"])
                survey = self._survey(sid, newest["survey_id"])
            values = self.balance._current(sid)
            cond = self.balance.bus.conditions(sid)
            meta = self.balance.units[sid]
            good = {k for k, v in values.items() if meta[k]["participate"] and not v["quality"]}
            use = {k: v[0] for k, v in sigs.items() if k in good}
            tg = {k: values[k]["tg_c"] for k in use}
            mean_tr = st.fmean(values[k]["tr_c"] for k in use) if use else 0.0
            offs, room, clipped = offsets_for(use, tg, cond["tout"], mean_tr)
            if not offs:
                raise BalanceError("BAD_REQUEST", "可计算的单元不足 2 个，或当前工况无法换算（供温过低、读数异常）")

            run = self.balance.runs.get(sid)
            if survey_id and stats:
                part = len(good)
                if len(use) < MIN_COVERAGE * part:
                    warnings.append(f"只覆盖了 {len(use)}/{part} 个单元，未抽到的单元偏移保持不变，全站效果有限")
                few = sum(1 for k in use if stats["units"][k]["n"] < MIN_HOUSEHOLDS)
                if few:
                    warnings.append(f"{few} 个单元抽样不足 {MIN_HOUSEHOLDS} 户，结果受住户个体差异影响大")
                if stats["lam_mean"] < 0.3:
                    warnings.append("当前样本分辨不出单元间的室温差异（收缩系数很低），建议增加户数后再应用")
                if survey["run_status"] != "stable":
                    warnings.append("抽样时二网未处于稳态，室温与回温可能不对应")
                elif survey["stable_min"] is not None and survey["stable_min"] < SETTLE_MIN:
                    warnings.append(f"抽样时达稳态仅 {survey['stable_min'] / 60:.0f} 小时，室温可能还没跟上（建议 24 小时以上）")
            gap = cond["tout"] - survey["tout_c"]
            if abs(gap) > WEATHER_GAP_C:
                warnings.append(f"室外温度比抽样时{'高' if gap > 0 else '低'} {abs(gap):.0f}℃，建议值已按当前工况换算")

            rows = []
            for uid, value in offs.items():
                u, v = meta[uid], values[uid]
                cur = u["offset_c"]
                new = round(max(-OFFSET_LIMIT, min(OFFSET_LIMIT, cur + fraction * (value - cur))), 1)
                note = ""
                if new > cur and u["valve_pct"] >= 99.5:
                    note = "已全开，提高偏移对它不起作用"
                elif clipped[uid]:
                    note = f"超出 ±{OFFSET_LIMIT:.0f}℃ 已限幅，应现场核查"
                est = stats["units"].get(uid) if stats else None
                rows.append({"unit_id": uid, "name": u["name"], "n": sigs[uid][1], "room_mean_c": _r(est and est["mean"]),
                             "room_est_c": _r(est and est["est"]), "lam": _r(est and est["lam"]), "r": _r(sigs[uid][0], 3),
                             "current_c": cur, "suggested_c": round(value, 1), "new_c": new, "note": note})
            return {"survey_id": survey_id, "basis_survey_id": survey["survey_id"], "fraction": fraction,
                    "room_target_c": _r(room, 1), "tout_c": _r(cond["tout"], 1), "survey_tout_c": survey["tout_c"],
                    "warnings": warnings, "units": rows, "skipped": {meta[k]["name"]: why for k, why in skipped.items()},
                    "run_status": run["status"] if run else "idle"}

    def apply(self, sid: str, user: str, survey_id: str | None = None, fraction: float = 0.6,
              unit_ids: list[str] | None = None) -> dict:
        """按建议修改偏移（服务端重新计算，不接收客户端给的数值）。"""
        with self.lock:
            s = self.suggest(sid, survey_id, fraction)
            chosen = {r["unit_id"] for r in s["units"]} if unit_ids is None else set(unit_ids)
            unknown = chosen - {r["unit_id"] for r in s["units"]}
            if unknown:
                raise BalanceError("BAD_REQUEST", f"这些单元没有建议值：{'、'.join(sorted(unknown))}")
            if survey_id:                                    # 采用这一批：保存单元热特征，供换天气时换算
                self.db.upsert(balance_unit_signatures, [{
                    "unit_id": r["unit_id"], "station_id": sid, "r": r["r"], "n_households": r["n"],
                    "survey_id": survey_id, "updated_at": utcnow()} for r in s["units"]])
            changes = {r["unit_id"]: (r["current_c"], r["new_c"]) for r in s["units"]
                       if r["unit_id"] in chosen and r["new_c"] != r["current_c"]}
            self.balance.set_offsets(sid, {k: v[1] for k, v in changes.items()}, user)
            self.balance.audit("balance_room_apply", user, sid,
                               {"survey_id": survey_id, "fraction": fraction, "offsets": changes}, "ok")
            return {"n_changed": len(changes)}
