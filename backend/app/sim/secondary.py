"""二次管网仿真：一个热力站下各楼栋单元的水力与热力响应（二网平衡用，docs/二网平衡设计.md 第 7 节）。

水力：泵扬程曲线 H = H0·s² − a·Q²；干管沿楼栋由近到远串联；同一楼栋的单元支路并联。
      支路阻力 = 管道阻力 + 平衡阀阻力，流通能力 C(v) = k·G设计·sqrt(1.3 / (1 + 0.3 / v³))。
      用串并联等效阻力直接求解，因此关小一个阀会让其他单元流量上升。
热力：单元按换热单元数模型，回温稳态值 = 室温 + (供温 − 室温)·exp(−UA / (G·c))；
      回温经两级一阶滞后（10 min、15 min），室温按建筑热惯性（config.ROOM_TAU_H）缓慢变化。

所有差异（支路偏大偏小、散热面积偏差、近远端压差、个别故障）由固定种子生成，重启后一致。
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass

from ..config import CP, ROOM_TAU_H

# 故障样例：用来检验“最不利点但正常”的判定
SIM_FAULTS = {"ST02-B03-U2": "blocked", "ST07-B02-U1": "offline"}

TAU_TR_1, TAU_TR_2 = 10.0, 15.0      # 回温两级滞后 min
T_ROOM_REF = 20.0
PUMP_SHUTOFF = 1.3                   # 零流量扬程 / 额定扬程


def valve_factor(pct: float) -> float:
    """阀位 → 支路流通能力（相对全开）。"""
    v = max(pct, 1.0) / 100.0
    return math.sqrt(1.3 / (1.0 + 0.3 / v ** 3))


def _lag(cur: float, target: float, dt: float, tau: float) -> float:
    return cur + (target - cur) * (1.0 - math.exp(-dt / tau))


@dataclass
class UnitSim:
    unit_id: str
    node: int                   # 楼栋序号（0 为离换热站最近）
    design_flow: float          # t/h
    cond: float                 # 全开时单位压差下的流量
    ua: float                   # kW/K（散热器）
    loss: float                 # kW/K（围护结构）
    valve: float = 100.0
    flow: float = 0.0
    tg: float = 50.0
    tr_mid: float = 40.0
    tr: float = 40.0
    room: float = 20.0
    fault: str = ""


class StationNetwork:
    def __init__(self, station_id: str, units: list[dict], ref_flow_tph: float, ref_ts2: float, ref_tr2: float,
                 ref_tout: float, ref_pump_freq: float):
        """units: [{unit_id, building_id, area_m2}]；ref_*：建网时刻的站二次侧工况，用来标定设计流量和散热能力。"""
        self.station_id = station_id
        self.ref_pump_freq = max(ref_pump_freq, 1.0)
        rng = random.Random(f"balance-{station_id}")
        buildings = sorted({u["building_id"] for u in units})
        self.n_nodes = len(buildings)
        area = sum(u["area_m2"] for u in units) or 1.0
        ref_flow = max(ref_flow_tph, 20.0)
        dt_ratio = max(ref_tr2 - T_ROOM_REF, 5.0) / max(ref_ts2 - T_ROOM_REF, 10.0)
        ntu = min(0.8, max(0.15, -math.log(min(0.92, max(0.4, dt_ratio)))))
        out_gap = max(T_ROOM_REF - ref_tout, 8.0)
        self.units: dict[str, UnitSim] = {}
        for u in units:
            g_d = ref_flow * u["area_m2"] / area
            c_d = g_d / 3.6 * CP                                   # kW/K
            k = math.exp(rng.gauss(0, 0.20))                       # 支路偏大 / 偏小
            ua = ntu * c_d * math.exp(rng.gauss(0, 0.07))          # 散热面积偏差
            loss = c_d * (1 - math.exp(-ntu)) * (ref_ts2 - T_ROOM_REF) / out_gap * math.exp(rng.gauss(0, 0.04))
            fault = SIM_FAULTS.get(u["unit_id"], "")
            if fault == "blocked":
                k *= 0.12
            self.units[u["unit_id"]] = UnitSim(u["unit_id"], buildings.index(u["building_id"]), g_d, g_d * k, ua, loss,
                                               fault=fault)
        # 干管阻力：设计流量下首端节点压差 1.25、末端 0.75（支路额定压差记为 1）
        node_flow = [sum(x.design_flow for x in self.units.values() if x.node == j) for j in range(self.n_nodes)]
        downstream = [sum(node_flow[j:]) for j in range(self.n_nodes)]
        self.r_main = [0.15 / downstream[0] ** 2]
        for j in range(1, self.n_nodes):
            self.r_main.append(0.5 / (self.n_nodes - 1) / downstream[j] ** 2)
        q_nom = downstream[0]
        self.h0 = PUMP_SHUTOFF * 1.4
        self.a = (PUMP_SHUTOFF - 1.0) * 1.4 / q_nom ** 2
        self._rng = random.Random(f"balance-noise-{station_id}")

    # ------------------------------------------------------------------ 水力
    def hydraulics(self, pump_freq: float) -> float:
        """按当前阀位求各单元流量，返回总流量 t/h。"""
        nodes: list[list[UnitSim]] = [[] for _ in range(self.n_nodes)]
        for u in self.units.values():
            nodes[u.node].append(u)
        cond = [sum(u.cond * valve_factor(u.valve) for u in n) for n in nodes]
        # 由远及近合并：节点 j 的并联支路 ∥（下游干管 + 下游等效）
        s_eq = [0.0] * self.n_nodes                               # 节点处总导纳 Q/sqrt(ΔP)
        for j in range(self.n_nodes - 1, -1, -1):
            s = cond[j]
            if j + 1 < self.n_nodes:
                s += 1.0 / math.sqrt(self.r_main[j + 1] + 1.0 / s_eq[j + 1] ** 2)
            s_eq[j] = s
        r_total = self.r_main[0] + 1.0 / s_eq[0] ** 2
        speed = pump_freq / self.ref_pump_freq
        total = math.sqrt(self.h0 * speed ** 2 / (r_total + self.a))
        q, dp = total, self.h0 * speed ** 2 - self.a * total ** 2
        for j in range(self.n_nodes):
            dp = max(dp - self.r_main[j] * q ** 2, 0.0)
            for u in nodes[j]:
                u.flow = u.cond * valve_factor(u.valve) * math.sqrt(dp)
            q = max(q - sum(u.flow for u in nodes[j]), 0.0)
        return total

    # ------------------------------------------------------------------ 热力
    def _targets(self, u: UnitSim, ts2: float, tout: float) -> tuple[float, float]:
        tg = ts2 - 0.4 * u.node / max(self.n_nodes - 1, 1)
        c = max(u.flow / 3.6 * CP, 1e-3)
        eff = 1.0 - math.exp(-u.ua / c)
        room = (c * eff * tg + u.loss * tout) / (c * eff + u.loss)
        return tg, room

    def settle(self, ts2: float, tout: float, pump_freq: float):
        """直接置为当前阀位下的稳态。"""
        self.hydraulics(pump_freq)
        for u in self.units.values():
            u.tg, u.room = self._targets(u, ts2, tout)
            u.tr = u.tr_mid = u.room + (u.tg - u.room) * math.exp(-u.ua / max(u.flow / 3.6 * CP, 1e-3))

    def step(self, minutes: float, ts2: float, tout: float, pump_freq: float):
        self.hydraulics(pump_freq)
        for u in self.units.values():
            u.tg, room_ss = self._targets(u, ts2, tout)
            u.room = _lag(u.room, room_ss, minutes, ROOM_TAU_H * 60)
            tr_ss = u.room + (u.tg - u.room) * math.exp(-u.ua / max(u.flow / 3.6 * CP, 1e-3))
            u.tr_mid = _lag(u.tr_mid, tr_ss, minutes, TAU_TR_1)
            u.tr = _lag(u.tr, u.tr_mid, minutes, TAU_TR_2)

    # ------------------------------------------------------------------ 热量表读数
    def read(self, unit_id: str) -> dict:
        u = self.units[unit_id]
        if u.fault == "offline":
            return {"unit_id": unit_id, "online": False, "tg_c": None, "tr_c": None, "flow_tph": None, "heat_kw": None,
                    "valve_pct": u.valve}
        g = self._rng.gauss
        tg, tr = u.tg + g(0, 0.04), u.tr + g(0, 0.07)
        flow = max(u.flow * (1 + g(0, 0.004)), 0.0)
        return {"unit_id": unit_id, "online": True, "tg_c": round(tg, 2), "tr_c": round(tr, 2), "flow_tph": round(flow, 3),
                "heat_kw": round(flow / 3.6 * CP * (tg - tr), 2), "valve_pct": u.valve}
