"""机组启停与负荷分配（unit commitment）——燃气锅炉房、热泵能源站的 optimize_dispatch。

问题：未来若干小时内，决定每台机组每小时是否运行（启停）及出力，使总成本（燃料/电费 + 启动成本）最小，
并满足逐时供热负荷（AI 预测 P50）。

模型（混合整数线性规划 MILP，scipy.optimize.milp / HiGHS，整段时域一起求解）：
  · 启停变量：u_it ∈ {0,1} 运行状态，v_it 启动、w_it 停机：v_it − w_it = u_it − u_i,t−1（u_i,−1 为当前状态）
  · 最小负荷只在运行时生效：出力用负荷率断点 r_k 的组合表示 q_it = C_i·Σ_k λ_itk·r_k，Σ_k λ_itk = u_it，
    第一个断点就是最小负荷率，所以 u=1 时 q ∈ [r_min·C, C]，u=0 时 q = 0
  · 输入功率（燃气/电）为负荷率的分段线性函数：in_it = C_i·s_it·Σ_k λ_itk·g_k，
    锅炉 g = r/η(r)，热泵 g = r/plf(r) 且 s_it = 1/COP_满负荷,t（随供水温度与污水温度逐时变化）。
    曲线非凸时（如锅炉效率在 75% 负荷率最高）加段选择二进制变量 y（SOS2），保证只在相邻断点之间插值
  · 最短运行/停机时间（Rajan–Takriti 约束）：
        Σ_{τ=t−UT+1..t} v_iτ ≤ u_it，   Σ_{τ=t−DT+1..t} w_iτ ≤ 1 − u_it
    并按当前状态及已持续时长固定开头几个小时
  · 蓄热罐：soc_t = soc_t−1 + η·充 − 放/η，0 ≤ soc ≤ 容量，充放互斥（二进制），期末不少于期初
  · 热平衡：Σ_i q_it + 放_t − 充_t = D_t
目标：Σ 输入功率 × 价格 + Σ 启动次数 × 启动成本（期初运行、期末停机的机组另计一次再启动成本，消除期末效应）。
成本报告一律用真实曲线（η(r)、COP·plf(r) 非线性形式）复算，并给出与 MILP 目标的差。
结果经独立自检（热平衡、容量/最小负荷、最短运行/停机、蓄热罐）。

所有参数来自 dispatch_units.toml（假设值），设备模型见 app/plant.py。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import coo_matrix

from .. import plant
from ..config import GAS_LHV_MJ, PRICE

TOL = 1e-4


class UcError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _r(v, n=2):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else round(f, n)


# ---------------------------------------------------------------- 稀疏 MILP 构造器
class Model:
    def __init__(self):
        self.lb, self.ub, self.integ, self.c = [], [], [], []
        self.ri, self.ci, self.vals, self.lo, self.hi = [], [], [], [], []

    def var(self, n: int, lb=0.0, ub=np.inf, integer=False, cost=0.0) -> np.ndarray:
        start = len(self.lb)
        self.lb += [lb] * n
        self.ub += [ub] * n
        self.integ += [1 if integer else 0] * n
        self.c += list(np.broadcast_to(np.asarray(cost, float), (n,)))
        return np.arange(start, start + n)

    def row(self, idx, vals, lo=-np.inf, hi=np.inf):
        r = len(self.lo)
        idx = list(idx)
        vals = list(np.broadcast_to(np.asarray(vals, float), (len(idx),)))
        self.ri += [r] * len(idx)
        self.ci += idx
        self.vals += vals
        self.lo.append(lo)
        self.hi.append(hi)

    def solve(self, time_limit: float = 20.0, gap: float = 1e-4):
        n = len(self.lb)
        A = coo_matrix((self.vals, (self.ri, self.ci)), shape=(len(self.lo), n)).tocsr()
        res = milp(np.array(self.c), constraints=LinearConstraint(A, np.array(self.lo), np.array(self.hi)),
                   integrality=np.array(self.integ), bounds=Bounds(np.array(self.lb), np.array(self.ub)),
                   options={"time_limit": time_limit, "mip_rel_gap": gap, "presolve": True})
        return res


# ---------------------------------------------------------------- 机组描述
@dataclass
class Unit:
    id: str
    name: str
    kind: str                       # boiler / heatpump / eboiler
    cap: float                      # MW 热
    r: np.ndarray                   # 负荷率断点（第一个为最小负荷率）
    g: np.ndarray                   # 每 MW 容量在断点处的“标准化输入”（乘 scale_t 得输入 MW）
    scale: np.ndarray               # 逐时输入系数（热泵 = 1/COP_满负荷,t；其他 = 1）
    price: np.ndarray               # 逐时输入价格 元/MWh（燃气折算或电价）
    true_input: Callable            # (q 数组, t 数组) → 真实输入 MW
    start_cost: float = 0.0
    min_up: int = 0
    min_down: int = 0
    commit: bool = True
    init_on: bool = True
    init_h: int = 24
    meta: dict = field(default_factory=dict)

    @property
    def rmin(self) -> float:
        return float(self.r[0])

    def convex(self) -> bool:
        s = np.diff(self.g) / np.diff(self.r)
        return bool(np.all(np.diff(s) >= -1e-12))


@dataclass
class Storage:
    id: str
    cap: float
    pmax: float
    eta: float
    soc0: float


def _breakpoints(rmin: float, curve_r: np.ndarray) -> np.ndarray:
    pts = [rmin] + [float(x) for x in curve_r if x > rmin + 1e-9] + [1.0]
    return np.unique(np.round(pts, 6))


def gas_price_per_mwh() -> float:
    """燃气按低位热值折算的输入价格：元 / MWh 燃料热量。"""
    return PRICE["gas"] * 3600.0 / GAS_LHV_MJ


# ---------------------------------------------------------------- 启停约束（MILP 与独立核对共用的定义）
def add_commitment(m: Model, T: int, u: np.ndarray, v: np.ndarray, w: np.ndarray, unit) -> None:
    init = 1.0 if unit.init_on else 0.0
    for t in range(T):
        if t == 0:
            m.row([v[0], w[0], u[0]], [1, -1, -1], -init, -init)
        else:
            m.row([v[t], w[t], u[t], u[t - 1]], [1, -1, -1, 1], 0, 0)
        if unit.min_up > 1:
            win = list(range(max(0, t - unit.min_up + 1), t + 1))
            m.row([v[k] for k in win] + [u[t]], [1] * len(win) + [-1], hi=0)
        if unit.min_down > 1:
            win = list(range(max(0, t - unit.min_down + 1), t + 1))
            m.row([w[k] for k in win] + [u[t]], [1] * len(win) + [1], hi=1)
    # 期末效应：开始时运行、期末停机的机组，之后（采暖期内）还要再启动，计一次再启动成本；
    # 否则优化会在最后一两个小时“免费”停机（再启动成本落在时域之外）
    if unit.init_on and unit.start_cost > 0:
        e = m.var(1, 0, 1, cost=unit.start_cost)
        m.row([e[0], u[T - 1]], [1, 1], lo=1)
    # 当前状态尚未满足最短运行/停机时间时，开头几个小时状态固定
    if unit.init_on:
        for t in range(min(T, max(0, unit.min_up - unit.init_h))):
            m.row([u[t]], [1], 1, 1)
    else:
        for t in range(min(T, max(0, unit.min_down - unit.init_h))):
            m.row([u[t]], [1], 0, 0)


def check_commitment(on: np.ndarray, init_on: bool, init_h: int, min_up: int, min_down: int) -> list[str]:
    """独立核对一台机组的启停序列是否满足最短运行/停机时间（含开始前已持续的时长）。"""
    errs = []
    seq = [bool(x) for x in on]
    state, run = bool(init_on), int(init_h)
    for t, s in enumerate(seq):
        if s == state:
            run += 1
            continue
        if state and run < min_up:
            errs.append(f"第 {t} 小时停机，但只连续运行了 {run}h（最短运行 {min_up}h）")
        if not state and run < min_down:
            errs.append(f"第 {t} 小时启动，但只停机了 {run}h（最短停机 {min_down}h）")
        state, run = s, 1
    return errs


def terminal_restart(on: np.ndarray, init_on: bool) -> int:
    """开始时运行、期末停机：计一次再启动（与 add_commitment 中的期末项一致）。"""
    return int(bool(init_on) and len(on) > 0 and int(on[-1]) == 0)


def count_starts(on: np.ndarray, init_on: bool) -> int:
    prev = np.concatenate([[1 if init_on else 0], np.asarray(on, int)[:-1]])
    return int(np.sum((np.asarray(on, int) == 1) & (prev == 0)))


# ---------------------------------------------------------------- 求解
def solve(units: list[Unit], D: np.ndarray, storage: Storage | None = None, *, time_limit: float = 20.0,
          gap: float = 1e-4, end_soc: float | None = None) -> dict:
    """end_soc：期末蓄热量下限（MWh），默认不少于期初。"""
    T = len(D)
    m = Model()
    U = []
    for un in units:
        # 增量（δ）分段线性：q = C·(r_0·u + Σ_k δ_k·Δr_k)，输入 = C·s_t·(g_0·u + Σ_k δ_k·Δg_k)，0 ≤ δ_k ≤ 1
        # 曲线非凸时用 z_k 强制按顺序填段：δ_k+1 ≤ z_k ≤ δ_k（比 λ + SOS2 的松弛更紧，求解快得多）
        K = len(un.r) - 1
        dr, dg = np.diff(un.r), np.diff(un.g)
        unit_cost = un.cap * un.scale * un.price                    # 元 / (MW 容量 · 单位标准化输入)
        if un.commit:
            u = m.var(T, 0, 1, integer=True, cost=unit_cost * un.g[0])
            v = m.var(T, 0, 1, integer=True, cost=un.start_cost)
            w = m.var(T, 0, 1, integer=True)
            add_commitment(m, T, u, v, w, un)
        else:
            u = m.var(T, 1, 1, cost=unit_cost * un.g[0])
            v = w = None
        d = m.var(T * K, 0, 1, cost=np.outer(unit_cost, dg).ravel()).reshape(T, K)
        z = None
        if K > 1 and not un.convex():
            z = m.var(T * (K - 1), 0, 1, integer=True).reshape(T, K - 1)
        for t in range(T):
            m.row([d[t, 0], u[t]], [1, -1], hi=0)
            for k in range(1, K):
                if z is not None:
                    m.row([d[t, k], z[t, k - 1]], [1, -1], hi=0)
                    m.row([z[t, k - 1], d[t, k - 1]], [1, -1], hi=0)
                else:
                    m.row([d[t, k], u[t]], [1, -1], hi=0)
        U.append({"u": u, "v": v, "w": w, "d": d, "dr": dr, "dg": dg})
    if storage:
        ch = m.var(T, 0, storage.pmax)
        dis = m.var(T, 0, storage.pmax)
        soc = m.var(T, 0, storage.cap)
        mode = m.var(T, 0, 1, integer=True)
        for t in range(T):
            m.row([ch[t], mode[t]], [1, -storage.pmax], hi=0)
            m.row([dis[t], mode[t]], [1, storage.pmax], hi=storage.pmax)
            idx, val = [soc[t], ch[t], dis[t]], [1, -storage.eta, 1 / storage.eta]
            if t > 0:
                idx.append(soc[t - 1])
                val.append(-1)
            m.row(idx, val, storage.soc0 if t == 0 else 0, storage.soc0 if t == 0 else 0)
        m.row([soc[T - 1]], [1], lo=min(storage.soc0 if end_soc is None else end_soc, storage.cap))
    for t in range(T):                                          # 热平衡
        idx, val = [], []
        for un, V in zip(units, U):
            idx += [V["u"][t]] + list(V["d"][t])
            val += [un.cap * un.r[0]] + list(un.cap * V["dr"])
        if storage:
            idx += [dis[t], ch[t]]
            val += [1, -1]
        m.row(idx, val, D[t], D[t])
    res = m.solve(time_limit, gap)
    if res.x is None:
        return {"ok": False, "message": res.message}
    x = res.x
    on = np.array([[int(round(x[V["u"][t]])) for t in range(T)] for V in U])
    q = np.array([[un.cap * (un.r[0] * on[i, t] + float(x[V["d"][t]] @ V["dr"])) for t in range(T)]
                  for i, (un, V) in enumerate(zip(units, U))])
    pwl = np.array([[un.cap * un.scale[t] * (un.g[0] * on[i, t] + float(x[V["d"][t]] @ V["dg"])) for t in range(T)]
                    for i, (un, V) in enumerate(zip(units, U))])
    q = np.where(on == 1, q, 0.0)
    _canonical_order(units, q, on, pwl)
    plan = {"ok": True, "q": q, "on": on, "input_pwl": pwl, "objective": float(res.fun),
            "mip_gap": float(getattr(res, "mip_gap", 0.0) or 0.0), "status": int(res.status)}
    if storage:
        plan.update(ch=x[ch], dis=x[dis], soc=x[soc])
    return plan


def _canonical_order(units: list[Unit], q: np.ndarray, on: np.ndarray, pwl: np.ndarray) -> None:
    """完全相同的机组（容量、曲线、价格一致）同一小时都在运行时，出力互换不改变成本与可行性，
    求解器给出的分配可能逐时来回互换；这里按机组编号把较大出力排在前面，便于运行人员执行。"""
    def sig(u):
        return (u.kind, u.cap, tuple(np.round(u.r, 9)), tuple(np.round(u.g, 9)),
                tuple(np.round(u.scale, 9)), tuple(np.round(u.price, 9)))
    groups: dict = {}
    for i, u in enumerate(units):
        groups.setdefault(sig(u), []).append(i)
    for idx in groups.values():
        if len(idx) < 2:
            continue
        for t in range(q.shape[1]):
            run = [i for i in idx if on[i, t]]
            if len(run) < 2:
                continue
            order = sorted(run, key=lambda i: -q[i, t])
            q[run, t], pwl[run, t] = q[order, t].copy(), pwl[order, t].copy()


# ---------------------------------------------------------------- 评估与自检
def evaluate(units: list[Unit], plan: dict) -> dict:
    """用真实曲线计算输入能量、费用与启动成本。"""
    T = plan["q"].shape[1]
    tt = np.arange(T)
    inp = np.array([np.where(plan["on"][i] == 1, un.true_input(plan["q"][i], tt), 0.0) for i, un in enumerate(units)])
    energy_yuan = np.array([inp[i] * un.price for i, un in enumerate(units)])
    starts = np.array([count_starts(plan["on"][i], un.init_on) if un.commit else 0 for i, un in enumerate(units)])
    term = np.array([terminal_restart(plan["on"][i], un.init_on) if un.commit else 0 for i, un in enumerate(units)])
    start_yuan = float(sum((s + e) * un.start_cost for s, e, un in zip(starts, term, units)))
    return {"input": inp, "energy_yuan": energy_yuan, "starts": starts, "terminal_restarts": term, "start_yuan": start_yuan,
            "total_yuan": float(energy_yuan.sum()) + start_yuan}


def check(units: list[Unit], plan: dict, D: np.ndarray, storage: Storage | None = None,
          strict_commitment: bool = True) -> list[str]:
    errs = []
    heat = plan["q"].sum(axis=0)
    if storage:
        heat = heat + plan["dis"] - plan["ch"]
    if np.abs(heat - D).max() > 1e-3:
        errs.append(f"热平衡误差 {np.abs(heat - D).max():.4f} MW")
    for i, un in enumerate(units):
        q, on = plan["q"][i], plan["on"][i]
        if np.any(q > un.cap + TOL):
            errs.append(f"{un.id} 出力超过容量")
        if np.any((on == 1) & (q < un.rmin * un.cap - 1e-3)):
            t = int(np.argmax((on == 1) & (q < un.rmin * un.cap - 1e-3)))
            errs.append(f"{un.id} 第 {t} 小时运行负荷 {q[t]:.2f} MW 低于最小负荷 {un.rmin * un.cap:.2f} MW")
        if np.any((on == 0) & (q > TOL)):
            errs.append(f"{un.id} 停机时仍有出力")
        if un.commit and strict_commitment:
            errs += [f"{un.id} {e}" for e in check_commitment(on, un.init_on, un.init_h, un.min_up, un.min_down)]
    if storage:
        soc = np.concatenate([[storage.soc0], plan["soc"]])
        dyn = soc[1:] - soc[:-1] - storage.eta * plan["ch"] + plan["dis"] / storage.eta
        if np.abs(dyn).max() > 1e-3:
            errs.append("蓄热罐能量平衡不闭合")
        if plan["soc"].min() < -1e-3 or plan["soc"].max() > storage.cap + 1e-3:
            errs.append("蓄热量越限")
        if np.any((plan["ch"] > 1e-3) & (plan["dis"] > 1e-3)):
            errs.append("蓄热罐同时充放")
    return errs


# ---------------------------------------------------------------- 站级：机组构造
def _unit_params(cfg: dict, uid: str) -> dict:
    return (cfg.get("units") or {}).get(uid, {})


def build_units(src, cfg: dict, *, T: int, price_elec: np.ndarray, ts1: np.ndarray, tout: np.ndarray,
                init_on: dict[str, bool]) -> list[Unit]:
    init_h = int((cfg.get("initial") or {}).get("hours_in_state", 24))
    out = []
    gp = gas_price_per_mwh()
    t_src = plant.source_temp(tout, cfg)
    copf = plant.cop_full(ts1, t_src, cfg)
    for u in src.units:
        if u["type"] not in ("boiler", "heatpump", "eboiler"):
            continue
        p = _unit_params(cfg, u["id"])
        cap = float(u["cap_mw"])
        rmin = float(p.get("min_load", 0.0))
        common = dict(id=u["id"], name=u["name"], kind=u["type"], cap=cap, start_cost=float(p.get("start_cost_yuan", 0)),
                      min_up=int(p.get("min_up_h", 0)), min_down=int(p.get("min_down_h", 0)),
                      commit=bool(p.get("commit", True)), init_on=bool(init_on.get(u["id"], True)), init_h=init_h)
        if u["type"] == "boiler":
            curve = np.asarray(cfg["boiler_model"]["eff"], float)
            r = _breakpoints(rmin, curve[:, 0])
            g = r / plant.boiler_eff(r, cfg)
            out.append(Unit(**common, r=r, g=g, scale=np.ones(T), price=np.full(T, gp),
                            true_input=lambda q, t, c=cap: q / plant.boiler_eff(q / c, cfg)))
        elif u["type"] == "heatpump":
            curve = np.asarray(cfg["heatpump_model"]["plf"], float)
            r = _breakpoints(rmin, curve[:, 0])
            g = r / plant.plf(r, cfg)
            out.append(Unit(**common, r=r, g=g, scale=1.0 / copf, price=1000.0 * price_elec,
                            true_input=lambda q, t, c=cap: q / (copf[t] * plant.plf(q / c, cfg)),
                            meta={"cop_full": copf, "t_source": t_src}))
        else:
            eff = plant.eboiler_eff(cfg)
            r = _breakpoints(rmin, np.array([1.0])) if rmin > 0 else np.array([0.0, 1.0])
            out.append(Unit(**common, r=r, g=r / eff, scale=np.ones(T), price=1000.0 * price_elec,
                            true_input=lambda q, t: q / eff))
    return out


def build_storage(src, cfg: dict, soc0_pct: float) -> Storage | None:
    for u in src.units:
        if u["type"] == "tank":
            s = (cfg.get("storage") or {}).get(u["id"])
            if s:
                cap = float(s["capacity_mwh"])
                return Storage(u["id"], cap, float(s["max_power_mw"]), float(s["eta"]), float(np.clip(soc0_pct, 0, 100)) / 100 * cap)
    return None


# ---------------------------------------------------------------- 站级：现行规则（对比基准）
def rule_boilers(units: list[Unit], D: np.ndarray) -> dict:
    """现行规则：按单台 92% 负荷率加机（n = ⌈D / (0.92·C)⌉，至少 1 台），运行机组平均分配。"""
    U, T = len(units), len(D)
    cap = units[0].cap
    n = np.clip(np.ceil(np.maximum(D, 1e-6) / (cap * 0.92)), 1, U).astype(int)
    on = np.array([[1 if i < n[t] else 0 for t in range(T)] for i in range(U)])
    q = on * (D / n)
    return {"q": q, "on": on, "n": n}


def rule_heatpump(units: list[Unit], storage: Storage, D: np.ndarray, hours: np.ndarray) -> dict:
    """现行规则：热泵满发（各台平均分配）；谷电（23–7 时）电极锅炉补足并给蓄热罐充热，其他时段先放热再开电极锅炉。"""
    T = len(D)
    hps = [i for i, u in enumerate(units) if u.kind == "heatpump"]
    ebs = [i for i, u in enumerate(units) if u.kind == "eboiler"]
    hp_cap = sum(units[i].cap for i in hps)
    eb_cap = sum(units[i].cap for i in ebs)
    q = np.zeros((len(units), T))
    ch, dis, soc = np.zeros(T), np.zeros(T), np.zeros(T)
    s = storage.soc0
    for t in range(T):
        hp = min(D[t], hp_cap)
        rest = D[t] - hp
        if hours[t] >= 23 or hours[t] < 7:
            room = (storage.cap - s) / storage.eta
            eb = min(eb_cap, rest + min(room, storage.pmax))
            ch[t] = max(0.0, eb - rest)
            s = min(storage.cap, s + storage.eta * ch[t])
        else:
            dis[t] = min(rest, s * storage.eta, storage.pmax)
            s -= dis[t] / storage.eta
            eb = rest - dis[t]
        soc[t] = s
        for i in hps:
            q[i, t] = hp * units[i].cap / hp_cap
        for i in ebs:
            q[i, t] = eb * units[i].cap / eb_cap
    on = (q > 1e-6).astype(int)
    for i in ebs:
        on[i] = 1
    return {"q": q, "on": on, "ch": ch, "dis": dis, "soc": soc}


# ---------------------------------------------------------------- 站级：入口
def run_station(src, D: np.ndarray, tout: np.ndarray, ts1: np.ndarray, labels: list[str], price_elec: np.ndarray,
                init_on: dict[str, bool], soc0_pct: float = 40.0, cfg: dict | None = None) -> dict:
    cfg = cfg or plant.load_config()
    T = len(D)
    hours = np.array([int(x.split(" ")[1][:2]) for x in labels])
    units = build_units(src, cfg, T=T, price_elec=price_elec, ts1=ts1, tout=tout, init_on=init_on)
    if not units:
        raise UcError("NO_UNIT_DATA", f"{src.name} 没有可调度的机组")
    storage = build_storage(src, cfg, soc0_pct)
    cap = sum(u.cap for u in units) + (storage.pmax if storage else 0)
    if D.max() > cap + 1e-6:
        raise UcError("OVER_CAPACITY", f"预测最大负荷 {D.max():.1f} MW 超过机组{'与蓄热罐' if storage else ''}合计能力 {cap:.1f} MW")
    sv = cfg.get("solver") or {}
    plan = solve(units, D, storage, time_limit=float(sv.get("time_limit_s", 20)), gap=float(sv.get("mip_rel_gap", 1e-4)))
    if not plan["ok"]:
        raise UcError("INFEASIBLE", f"混合整数规划无可行解：{plan['message']}"
                                    "（检查最小负荷、最短运行/停机时间与当前机组状态是否与预测负荷冲突）")
    errs = check(units, plan, D, storage)
    if errs:
        raise UcError("CHECK_FAILED", "优化结果自检未通过：" + "；".join(errs))
    is_hp = storage is not None or any(u.kind == "heatpump" for u in units)
    rule = rule_heatpump(units, storage, D, hours) if is_hp and storage else rule_boilers(units, D)
    eo, eb = evaluate(units, plan), evaluate(units, rule)
    rule_issues = check(units, rule, D, storage)
    # MILP 用分段线性的效率曲线，成本按真实曲线复算，两者可差几十元；节省本来很小时优化方案可能略贵于现行规则。
    # 无蓄热（两方案可直接比较）且规则方案满足全部约束时，推荐两者中较便宜的一个
    if not is_hp and storage is None and not rule_issues and eb["total_yuan"] < eo["total_yuan"]:
        plan, eo = {**plan, "on": rule["on"], "q": rule["q"]}, eb
    base_total, opt_total = eb["total_yuan"], eo["total_yuan"]
    cmp_total = opt_total
    if storage:
        # 现行规则期末蓄热量与推荐计划不同（规则常把罐放空），直接比较不公平：
        # 另解一次“期末蓄热不少于规则期末值”的同一问题，用它和规则比较节省；推荐计划多出的部分是把罐充回的成本
        cmp = solve(units, D, storage, time_limit=float(sv.get("time_limit_s", 20)),
                    gap=float(sv.get("mip_rel_gap", 1e-4)), end_soc=float(rule["soc"][-1]))
        if cmp["ok"] and not check(units, cmp, D, storage):
            cmp_total = evaluate(units, cmp)["total_yuan"]
    saving = base_total - cmp_total
    starts_o, starts_b = int(eo["starts"].sum()), int(eb["starts"].sum())

    rows = []
    for t in range(T):
        row = {"t": labels[t], "price": _r(price_elec[t], 2), "demand_mw": _r(D[t])}
        for i, un in enumerate(units):
            row[f"{un.id}_on"] = int(plan["on"][i, t])
            row[f"{un.id}_q"] = _r(plan["q"][i, t])
        if is_hp:
            hp_idx = [i for i, u in enumerate(units) if u.kind == "heatpump"]
            eb_idx = [i for i, u in enumerate(units) if u.kind == "eboiler"]
            hp_q = float(plan["q"][hp_idx, t].sum())
            hp_in = float(eo["input"][hp_idx, t].sum())
            copf = units[hp_idx[0]].meta["cop_full"][t] if hp_idx else None
            row.update(hp_mw=_r(hp_q), eb_mw=_r(plan["q"][eb_idx, t].sum()), hp_on=int(plan["on"][hp_idx, t].sum()),
                       hp_rule_on=int(rule["on"][hp_idx, t].sum()),
                       charge_mw=_r(plan["ch"][t] if storage else 0), discharge_mw=_r(plan["dis"][t] if storage else 0),
                       soc_pct=_r(plan["soc"][t] / storage.cap * 100, 1) if storage else None,
                       soc_rule_pct=_r(rule["soc"][t] / storage.cap * 100, 1) if storage else None,
                       cop=_r(hp_q / hp_in if hp_in > 1e-6 else copf), cop_full=_r(copf),
                       t_source=_r(units[hp_idx[0]].meta["t_source"][t], 1) if hp_idx else None,
                       t_supply=_r(ts1[t], 1))
        else:
            n_on = int(plan["on"][:, t].sum())
            gas_mw = float(eo["input"][:, t].sum())
            row.update(boilers_opt=n_on, boilers_rule=int(rule["n"][t]),
                       part_load_pct=_r(D[t] / (n_on * units[0].cap) * 100, 1) if n_on else 0,
                       gas_nm3h=_r(gas_mw * 3600 / GAS_LHV_MJ, 0))
        rows.append(row)

    unit_info = [{"id": u.id, "name": u.name, "kind": u.kind, "cap_mw": u.cap, "min_load_pct": _r(u.rmin * 100, 0),
                  "start_cost_yuan": u.start_cost, "min_up_h": u.min_up, "min_down_h": u.min_down, "commit": u.commit,
                  "init_on": u.init_on, "starts_opt": int(eo["starts"][i]), "starts_rule": int(eb["starts"][i]),
                  "run_hours_opt": int(plan["on"][i].sum()), "run_hours_rule": int(rule["on"][i].sum())}
                 for i, u in enumerate(units)]
    findings = [f"总成本 {base_total:,.0f} → {cmp_total:,.0f} 元，节省 {saving:,.0f} 元"
                f"（{saving / base_total * 100:.1f}%）" if base_total > 0 else f"优化后总成本 {opt_total:,.0f} 元",
                f"启动次数：现行规则 {starts_b} 次，优化 {starts_o} 次；期末仍停机计再启动：规则 {int(eb['terminal_restarts'].sum())} 次、"
                f"优化 {int(eo['terminal_restarts'].sum())} 次（启动成本合计 {eb['start_yuan']:,.0f} → {eo['start_yuan']:,.0f} 元）"]
    if rule_issues:
        findings.append(f"现行规则有 {len(rule_issues)} 处不满足最小负荷或最短运行/停机约束，例如：{rule_issues[0]}"
                        "（规则基准仍按其实际运行计算成本，不剔除）")
    if is_hp:
        hp_idx = [i for i, u in enumerate(units) if u.kind == "heatpump"]
        copf = units[hp_idx[0]].meta["cop_full"]
        findings.append(f"热泵满负荷 COP 随供水温度与污水温度在 {copf.min():.2f}–{copf.max():.2f} 之间变化"
                        f"（供水 {ts1.min():.1f}–{ts1.max():.1f}℃，污水 {units[hp_idx[0]].meta['t_source'].min():.1f}–"
                        f"{units[hp_idx[0]].meta['t_source'].max():.1f}℃）")
        if storage:
            diff = opt_total - cmp_total
            findings.append(f"期末蓄热：现行规则 {rule['soc'][-1] / storage.cap * 100:.0f}%，推荐计划 {plan['soc'][-1] / storage.cap * 100:.0f}%"
                            f"（期初 {storage.soc0 / storage.cap * 100:.0f}%）。节省按“同样期末蓄热量”比较（{cmp_total:,.0f} 元）；"
                            + (f"推荐计划要把罐充回期初水平，比它多花 {diff:,.0f} 元" if diff >= 0 else
                               f"推荐计划只要求期末不低于期初，不必像现行规则那样蓄满，成本为 {opt_total:,.0f} 元"))
    method = ("混合整数线性规划（scipy milp / HiGHS）：逐时决定每台机组启停与出力，最小负荷只在运行时生效，"
              "含最短运行/停机时间与启动成本；输入功率按负荷率分段线性"
              + ("（热泵 COP 随供水温度与污水温度逐时变化，并乘部分负荷系数），蓄热罐充放互斥、期末不少于期初"
                 if is_hp else "（锅炉效率曲线非凸，用 SOS2 段选择变量）")
              + "；负荷取 AI 预测 P50；成本按真实曲线复算；结果经独立可行性自检")
    assumptions = [
        f"设备特性（效率曲线、COP 模型、最小负荷、启动成本、最短运行/停机时间）均为假设值（{Path(cfg['_path']).name}）",
        f"机组当前已处于该状态的时长无法从快照得知，按 {units[0].init_h}h 假设",
        "负荷取 AI 预测 P50，未考虑预测误差；不留旋转备用",
    ]
    if is_hp:
        assumptions.append("污水温度由室外温度经线性关系估算（未接实测），热泵最大制热量不随工况变化")
    return {
        "source_id": src.id, "source_name": src.name, "optimized": True, "horizon_h": T,
        "model": "uc_heatpump" if is_hp else "uc_boiler", "data_basis": cfg.get("meta", {}).get("data_basis"),
        "cost": {"baseline_yuan": _r(base_total, 0), "optimized_yuan": _r(cmp_total, 0), "saving_yuan": _r(saving, 0),
                 "plan_yuan": _r(opt_total, 0),
                 "saving_pct": _r(saving / base_total * 100, 1) if base_total > 0 else None,
                 "start_cost_baseline_yuan": _r(eb["start_yuan"], 0), "start_cost_optimized_yuan": _r(eo["start_yuan"], 0),
                 "end_soc_pct": {"baseline": _r(rule["soc"][-1] / storage.cap * 100, 1),
                                 "plan": _r(plan["soc"][-1] / storage.cap * 100, 1)} if storage else None,
                 "milp_vs_true_gap_yuan": _r(opt_total - plan["objective"], 1), "mip_gap": _r(plan["mip_gap"], 6)},
        "starts": {"baseline": starts_b, "optimized": starts_o},
        "units": unit_info, "schedule": rows, "findings": findings, "rule_issues": rule_issues[:20],
        "assumptions": assumptions, "config_file": cfg["_path"], "method": method,
    }
