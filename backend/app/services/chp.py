"""热电协同优化（设计文档 optimize_power_heat）。

问题：热电联产首站在未来若干小时内，要满足逐时供热负荷（取 AI 负荷预测 P50），同时决定各机组的
供热量 Q 与发电功率 P，使“燃料成本 − 上网售电收入”最小。

模型（线性规划，scipy HiGHS，整段时域一起求解）：
  · 运行区间：每台机组在（Q, P）平面上的允许区间是凸多边形（背压机组退化为线段）。用顶点的凸组合表示：
        Q_ut = Σ_v λ_utv·Q_v，P_ut = Σ_v λ_utv·P_v，Σ_v λ_utv = 1，λ ≥ 0
    这样任何形状的凸工况图都能直接用电厂给的角点，不需要推导半平面方程。
  · 煤耗：B = b0 + b1·P + b2·P² + bq·Q，b2 ≥ 0 为凸函数。LP 中用上境图（epigraph）表示：
        B_ut ≥ b0 + b1·P + b2·(2P_k·P − P_k²) + bq·Q   （在 K 个切点 P_k 处的切线）
    目标是最小化成本，所以 B 会贴在切线的最大值上；切线取得足够密时与真实曲线的差可以忽略，
    报告中的成本一律用真实曲线重新计算。
  · 热平衡：Σ_u Q_ut + Q_peak,t = D_t；尖峰锅炉 0 ≤ Q_peak ≤ 容量。
  · 爬坡：|P_ut − P_u,t−1| ≤ ramp_u（t=0 时相对当前出力，当前出力按“以热定电”的基准估计）。
  · 电网：全厂上网功率在 [min_total, max_total] 之内。
基准（现行运行方式，“以热定电”）：热负荷按各机组最大供热能力比例分配，超出部分由尖峰锅炉承担；
发电功率取该供热量下允许区间中的固定位置（配置 baseline.power_position），不随电价变化。

所有机组参数、煤耗曲线、电价都来自 chp_units.toml，全部是假设值（见该文件说明）。
"""
from __future__ import annotations

import math
import os
import tomllib
from pathlib import Path

import numpy as np
from scipy import optimize

CONFIG_PATH = Path(__file__).resolve().parents[1] / "chp_units.toml"
N_TANGENTS = 12


class ChpError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _r(v, n=2):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else round(f, n)


# ---------------------------------------------------------------- 配置
def load_config(path: str | os.PathLike | None = None) -> dict:
    p = Path(path or os.environ.get("HEATNET_CHP_CONFIG") or CONFIG_PATH)
    try:
        cfg = tomllib.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ChpError("NO_CONFIG", f"找不到热电机组配置文件 {p}") from None
    except tomllib.TOMLDecodeError as e:
        raise ChpError("BAD_CONFIG", f"热电机组配置文件格式错误：{e}") from None
    validate(cfg)
    cfg["_path"] = str(p)
    return cfg


def validate(cfg: dict):
    units = cfg.get("units") or []
    if not units:
        raise ChpError("BAD_CONFIG", "配置中没有机组（[[units]]）")
    seen = set()
    for u in units:
        uid = u.get("id")
        if not uid or uid in seen:
            raise ChpError("BAD_CONFIG", f"机组 id 缺失或重复：{uid}")
        seen.add(uid)
        reg = np.asarray(u.get("operating_region") or [], float)
        if reg.ndim != 2 or reg.shape[1] != 2 or len(reg) < 2:
            raise ChpError("BAD_CONFIG", f"{uid} 的 operating_region 须为至少 2 个 [Q, P] 顶点")
        if (reg < 0).any():
            raise ChpError("BAD_CONFIG", f"{uid} 的运行区间顶点不能为负")
        if len(reg) >= 3 and not _is_convex(reg):
            raise ChpError("BAD_CONFIG", f"{uid} 的运行区间须为按顺序排列的凸多边形")
        c = u.get("coal") or {}
        if any(k not in c for k in ("b0", "b1", "b2", "bq")) or c["b2"] < 0:
            raise ChpError("BAD_CONFIG", f"{uid} 的煤耗曲线须给出 b0、b1、b2（≥0）、bq")
        if float(u.get("ramp_mw_per_h", 0)) <= 0:
            raise ChpError("BAD_CONFIG", f"{uid} 的 ramp_mw_per_h 须为正数")
    pr = cfg.get("prices") or {}
    fi = pr.get("feed_in") or {}
    if any(k not in fi for k in ("peak", "flat", "valley")) or "coal_yuan_per_t" not in pr:
        raise ChpError("BAD_CONFIG", "prices 须包含 coal_yuan_per_t 与 feed_in.peak/flat/valley")
    pos = float((cfg.get("baseline") or {}).get("power_position", 0.7))
    if not 0 <= pos <= 1:
        raise ChpError("BAD_CONFIG", "baseline.power_position 须在 0–1 之间")


def _is_convex(pts: np.ndarray) -> bool:
    n = len(pts)
    sign = 0
    for i in range(n):
        a, b, c = pts[i], pts[(i + 1) % n], pts[(i + 2) % n]
        cross = (b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0])
        if abs(cross) < 1e-9:
            continue
        s = 1 if cross > 0 else -1
        if sign and s != sign:
            return False
        sign = s
    return True


# ---------------------------------------------------------------- 机组特性
def coal(u: dict, P, Q):
    c = u["coal"]
    P, Q = np.asarray(P, float), np.asarray(Q, float)
    return c["b0"] + c["b1"] * P + c["b2"] * P ** 2 + c["bq"] * Q


def q_range(u: dict) -> tuple[float, float]:
    reg = np.asarray(u["operating_region"], float)
    return float(reg[:, 0].min()), float(reg[:, 0].max())


def p_range(u: dict) -> tuple[float, float]:
    reg = np.asarray(u["operating_region"], float)
    return float(reg[:, 1].min()), float(reg[:, 1].max())


def p_interval_at(u: dict, q: float) -> tuple[float, float] | None:
    """供热量为 q 时允许的发电功率区间（多边形与竖线 Q=q 的交）；q 不在区间内返回 None。"""
    reg = np.asarray(u["operating_region"], float)
    qmin, qmax = reg[:, 0].min(), reg[:, 0].max()
    if q < qmin - 1e-9 or q > qmax + 1e-9:
        return None
    q = min(max(q, qmin), qmax)
    ps = []
    n = len(reg)
    edges = [(reg[i], reg[(i + 1) % n]) for i in range(n)] if n > 2 else [(reg[0], reg[1])]
    for a, b in edges:
        lo, hi = sorted((a[0], b[0]))
        if lo - 1e-9 <= q <= hi + 1e-9:
            if abs(b[0] - a[0]) < 1e-12:
                ps += [a[1], b[1]]
            else:
                ps.append(a[1] + (b[1] - a[1]) * (q - a[0]) / (b[0] - a[0]))
    return (min(ps), max(ps)) if ps else None


def feed_in_price(cfg: dict, hours) -> np.ndarray:
    fi = cfg["prices"]["feed_in"]
    h = np.asarray(hours)

    def mask(ranges):
        m = np.zeros(h.shape, bool)
        for a, b in ranges:
            m |= (h >= a) & (h < b)
        return m
    valley = mask(fi.get("valley_hours", [[23, 24], [0, 7]]))
    peak = mask(fi.get("peak_hours", [[8, 11], [17, 21]]))
    return np.where(valley, fi["valley"], np.where(peak, fi["peak"], fi["flat"])).astype(float)


def _peak_cost_per_mwh(cfg: dict) -> float:
    ph, pr = cfg.get("peak_heater") or {}, cfg["prices"]
    if not ph:
        return 0.0
    gas_per_mwh = 3600.0 / (pr.get("gas_lhv_mj_per_nm3", 35.9) * ph.get("efficiency", 0.92))   # Nm³/MWh
    return gas_per_mwh * pr.get("gas_yuan_per_nm3", 3.2)


# ---------------------------------------------------------------- 基准：以热定电
def baseline(cfg: dict, D: np.ndarray, power_position: float | None = None) -> dict:
    units = cfg["units"]
    pos = float((cfg.get("baseline") or {}).get("power_position", 0.7) if power_position is None else power_position)
    qcap = np.array([q_range(u)[1] for u in units])
    qmin = np.array([q_range(u)[0] for u in units])
    T, U = len(D), len(units)
    Q, P = np.zeros((U, T)), np.zeros((U, T))
    peak = np.zeros(T)
    for t in range(T):
        chp = min(D[t], qcap.sum())
        q = chp * qcap / qcap.sum()
        q = np.maximum(q, qmin)                    # 最小稳定供热量；多出的热量由减少其他机组抵消
        over = q.sum() - chp
        if over > 1e-9:
            flex = q - qmin
            q -= flex / flex.sum() * over if flex.sum() > 0 else 0
        Q[:, t] = q
        peak[t] = max(0.0, D[t] - q.sum())
        for i, u in enumerate(units):
            lo, hi = p_interval_at(u, Q[i, t]) or p_range(u)
            P[i, t] = lo + pos * (hi - lo)
    return {"Q": Q, "P": P, "peak": peak}


# ---------------------------------------------------------------- 优化
def optimize_plan(cfg: dict, D: np.ndarray, price: np.ndarray, p_init: np.ndarray | None = None) -> dict:
    units = cfg["units"]
    U, T = len(units), len(D)
    coal_price = float(cfg["prices"]["coal_yuan_per_t"])
    peak_cap = float((cfg.get("peak_heater") or {}).get("capacity_mw", 0.0))
    peak_cost = _peak_cost_per_mwh(cfg)
    grid = cfg.get("grid") or {}
    gmin, gmax = float(grid.get("min_total_mw", 0.0)), float(grid.get("max_total_mw", 1e9))

    regs = [np.asarray(u["operating_region"], float) for u in units]
    # 变量布局：每机组每小时 [λ_1..λ_V]、B；再接 Q_peak × T
    off, idx = 0, []
    for r in regs:
        idx.append((off, len(r)))
        off += T * (len(r) + 1)
    peak_off = off
    n = off + T

    def lam(i, t, v):
        o, V = idx[i]
        return o + t * (V + 1) + v

    def bvar(i, t):
        o, V = idx[i]
        return o + t * (V + 1) + V

    c = np.zeros(n)
    for i in range(U):
        for t in range(T):
            c[bvar(i, t)] = coal_price
            for v, (_, pv) in enumerate(regs[i]):
                c[lam(i, t, v)] = -1000.0 * price[t] * pv          # 售电收入（MW·h → kWh）
    c[peak_off:peak_off + T] = peak_cost

    A_eq, b_eq, A_ub, b_ub = [], [], [], []
    for t in range(T):
        row = np.zeros(n)                                           # 热平衡
        for i in range(U):
            for v, (qv, _) in enumerate(regs[i]):
                row[lam(i, t, v)] = qv
        row[peak_off + t] = 1
        A_eq.append(row)
        b_eq.append(D[t])
        for i in range(U):                                          # 凸组合
            row = np.zeros(n)
            for v in range(len(regs[i])):
                row[lam(i, t, v)] = 1
            A_eq.append(row)
            b_eq.append(1.0)
    for i, u in enumerate(units):                                   # 煤耗上境图
        cc = u["coal"]
        plo, phi = p_range(u)
        pts = np.linspace(plo, phi, N_TANGENTS) if cc["b2"] > 0 else [plo]
        for t in range(T):
            for pk in pts:
                # b0 + b1·P + b2·(2pk·P − pk²) + bq·Q − B ≤ 0
                row = np.zeros(n)
                for v, (qv, pv) in enumerate(regs[i]):
                    row[lam(i, t, v)] = (cc["b1"] + 2 * cc["b2"] * pk) * pv + cc["bq"] * qv
                row[bvar(i, t)] = -1
                A_ub.append(row)
                b_ub.append(-(cc["b0"] - cc["b2"] * pk * pk))
    for i, u in enumerate(units):                                   # 爬坡
        ramp = float(u["ramp_mw_per_h"])
        for t in range(T):
            row = np.zeros(n)
            for v, (_, pv) in enumerate(regs[i]):
                row[lam(i, t, v)] = pv
                if t > 0:
                    row[lam(i, t - 1, v)] = -pv
            prev = 0.0 if t > 0 else (p_init[i] if p_init is not None else None)
            if t == 0 and prev is None:
                continue
            A_ub.append(row)
            b_ub.append(ramp + prev)
            A_ub.append(-row)
            b_ub.append(ramp - prev)
    for t in range(T):                                              # 全厂上网功率
        row = np.zeros(n)
        for i in range(U):
            for v, (_, pv) in enumerate(regs[i]):
                row[lam(i, t, v)] = pv
        A_ub.append(row)
        b_ub.append(gmax)
        A_ub.append(-row)
        b_ub.append(-gmin)

    bounds = [(0, None)] * off + [(0, peak_cap)] * T
    res = optimize.linprog(c, A_ub=np.array(A_ub), b_ub=np.array(b_ub), A_eq=np.array(A_eq), b_eq=np.array(b_eq),
                           bounds=bounds, method="highs")
    if not res.success:
        return {"ok": False, "message": res.message}
    x = res.x
    Q, P = np.zeros((U, T)), np.zeros((U, T))
    for i in range(U):
        for t in range(T):
            w = np.array([x[lam(i, t, v)] for v in range(len(regs[i]))])
            Q[i, t], P[i, t] = w @ regs[i][:, 0], w @ regs[i][:, 1]
    return {"ok": True, "Q": Q, "P": P, "peak": x[peak_off:peak_off + T], "lp_objective": float(res.fun)}


def evaluate(cfg: dict, plan: dict, price: np.ndarray) -> dict:
    """用真实煤耗曲线计算一个运行计划的成本与收入。"""
    units = cfg["units"]
    coal_t = np.array([coal(u, plan["P"][i], plan["Q"][i]) for i, u in enumerate(units)])   # U×T
    coal_yuan = float(coal_t.sum() * cfg["prices"]["coal_yuan_per_t"])
    gas_yuan = float(plan["peak"].sum() * _peak_cost_per_mwh(cfg))
    power_mwh = float(plan["P"].sum())
    revenue = float((plan["P"].sum(axis=0) * price).sum() * 1000)
    return {"coal_t": coal_t, "coal_yuan": coal_yuan, "gas_yuan": gas_yuan, "power_mwh": power_mwh,
            "revenue_yuan": revenue, "net_cost_yuan": coal_yuan + gas_yuan - revenue}


def check_feasible(cfg: dict, plan: dict, D: np.ndarray, tol: float = 1e-3) -> list[str]:
    """独立核对计划是否满足热平衡、运行区间、爬坡（测试与结果自检用）。"""
    errs = []
    units = cfg["units"]
    heat = plan["Q"].sum(axis=0) + plan["peak"]
    if np.abs(heat - D).max() > tol:
        errs.append(f"热平衡误差 {np.abs(heat - D).max():.4f} MW")
    for i, u in enumerate(units):
        for t in range(len(D)):
            iv = p_interval_at(u, plan["Q"][i, t])
            if iv is None or not (iv[0] - tol <= plan["P"][i, t] <= iv[1] + tol):
                errs.append(f"{u['id']} 第 {t} 小时 (Q={plan['Q'][i, t]:.2f}, P={plan['P'][i, t]:.2f}) 超出运行区间")
                break
        dp = np.abs(np.diff(plan["P"][i]))
        if len(dp) and dp.max() > float(u["ramp_mw_per_h"]) + tol:
            errs.append(f"{u['id']} 爬坡 {dp.max():.2f} MW/h 超过限值")
    return errs


def run(cfg: dict, D: np.ndarray, labels: list[str], source_name: str) -> dict:
    hours = np.array([int(x.split(" ")[1][:2]) for x in labels])
    price = feed_in_price(cfg, hours)
    units = cfg["units"]
    qcap = sum(q_range(u)[1] for u in units) + float((cfg.get("peak_heater") or {}).get("capacity_mw", 0))
    if D.max() > qcap + 1e-6:
        raise ChpError("OVER_CAPACITY", f"预测最大负荷 {D.max():.1f} MW 超过机组与尖峰锅炉总供热能力 {qcap:.1f} MW")
    base = baseline(cfg, D)
    opt = optimize_plan(cfg, D, price, p_init=base["P"][:, 0])
    if not opt["ok"]:
        raise ChpError("INFEASIBLE", f"线性规划无可行解：{opt['message']}（检查最小稳定供热量、爬坡与电网约束）")
    errs = check_feasible(cfg, opt, D)
    if errs:
        raise ChpError("CHECK_FAILED", "优化结果自检未通过：" + "；".join(errs))
    eb, eo = evaluate(cfg, base, price), evaluate(cfg, opt, price)
    T = len(D)
    sched = []
    for t in range(T):
        row = {"t": labels[t], "price": _r(price[t], 3), "demand_mw": _r(D[t]), "peak_mw": _r(opt["peak"][t]),
               "power_mw": _r(opt["P"][:, t].sum()), "power_rule_mw": _r(base["P"][:, t].sum())}
        for i, u in enumerate(units):
            row[f"{u['id']}_q"] = _r(opt["Q"][i, t])
            row[f"{u['id']}_p"] = _r(opt["P"][i, t])
        sched.append(row)

    def summary(e):
        return {"coal_t": _r(e["coal_t"].sum(), 1), "coal_yuan": _r(e["coal_yuan"], 0), "gas_yuan": _r(e["gas_yuan"], 0),
                "power_mwh": _r(e["power_mwh"], 1), "revenue_yuan": _r(e["revenue_yuan"], 0),
                "net_cost_yuan": _r(e["net_cost_yuan"], 0)}
    saving = eb["net_cost_yuan"] - eo["net_cost_yuan"]
    fuel_base = eb["coal_yuan"] + eb["gas_yuan"]
    # 节省量很大程度取决于“现行方式”电出力取在区间的什么位置（假设），给出敏感性
    sens = []
    for pos in (0.0, 0.5, 0.7, 0.9, 1.0):
        e = evaluate(cfg, baseline(cfg, D, pos), price)
        sens.append({"power_position": pos, "baseline_net_cost_yuan": _r(e["net_cost_yuan"], 0),
                     "saving_yuan": _r(e["net_cost_yuan"] - eo["net_cost_yuan"], 0)})
    by_price = {}
    for k, name in (("peak", "峰"), ("flat", "平"), ("valley", "谷")):
        m = price == cfg["prices"]["feed_in"][k]
        if m.any():
            by_price[name] = {"hours": int(m.sum()), "power_rule_mwh": _r(base["P"][:, m].sum(), 1),
                              "power_opt_mwh": _r(opt["P"][:, m].sum(), 1)}
    findings = [f"净收益（售电 − 燃料）由 {-eb['net_cost_yuan']:,.0f} 元增至 {-eo['net_cost_yuan']:,.0f} 元，"
                f"增加 {saving:,.0f} 元，相当于基准燃料成本的 {saving / fuel_base * 100:.1f}%",
                f"节省量对“现行方式电出力位置”这一假设敏感：位置取 0–1 时为 {min(x['saving_yuan'] for x in sens):,.0f}"
                f"–{max(x['saving_yuan'] for x in sens):,.0f} 元"]
    if by_price.get("谷") and by_price.get("峰"):
        findings.append(f"谷段发电 {by_price['谷']['power_rule_mwh']}→{by_price['谷']['power_opt_mwh']} MWh，"
                        f"峰段 {by_price['峰']['power_rule_mwh']}→{by_price['峰']['power_opt_mwh']} MWh：低价时段压低电出力、"
                        "高价时段多发，供热量在机组间重新分配以扩大可调范围")
    if opt["peak"].max() > 1e-3:
        findings.append(f"尖峰锅炉最大出力 {opt['peak'].max():.1f} MW")
    return {
        "source_name": source_name, "optimized": True, "horizon_h": T, "data_basis": cfg.get("meta", {}).get("data_basis"),
        "units": [{"id": u["id"], "name": u["name"], "type": u["type"], "q_range_mw": list(q_range(u)),
                   "p_range_mw": list(p_range(u)), "operating_region": u["operating_region"]} for u in units],
        "cost": {"baseline": summary(eb), "optimized": summary(eo), "saving_yuan": _r(saving, 0),
                 "saving_pct_of_fuel": _r(saving / fuel_base * 100, 1) if fuel_base else None,
                 "lp_vs_true_gap_yuan": _r(eo["net_cost_yuan"] - opt["lp_objective"], 1)},
        "by_price_period": by_price, "baseline_sensitivity": sens, "schedule": sched, "findings": findings,
        "assumptions": [
            f"机组运行区间、煤耗曲线、爬坡速率、上网电价、煤价均为模拟的假设值（{Path(cfg['_path']).name}），不是真实机组数据",
            "负荷取 AI 负荷预测 P50；未考虑预测误差与机组启停（采暖期机组连续运行）",
            "假设电出力可在运行区间内按电价自由调整；实际受电网调度计划约束，可用配置中的 grid 上下限近似",
            f"对比基准“以热定电”：按供热能力比例分热，电出力取允许区间的 {cfg.get('baseline', {}).get('power_position', 0.7):.0%} 位置",
        ],
        "config_file": cfg["_path"],
        "method": "线性规划（HiGHS）：运行区间用工况图顶点的凸组合表示，煤耗二次曲线用切线上境图线性化（成本按真实曲线复算），"
                  "目标为燃料成本 − 售电收入，约束为逐时热平衡、尖峰锅炉容量、爬坡、全厂上网功率；结果经独立可行性自检",
    }
