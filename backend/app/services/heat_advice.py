"""按小时天气预报给出二次供温建议（节能运行），分“有室温反馈”和“无室温反馈”两种情况。

目标：在住户室温达标（机会约束）的前提下，各热力站供热量之和最小。只给建议，不下发。

一、室温动态模型（每站一个，两种情况相同）
    室温[t] = λ·室温[t−1] + (1−λ)·( 室外[t] + α·(二次均温[t] − 室外[t]) ) ，λ = exp(−1h/τ)
    α = k1/(k1+k2)（散热器与围护结构传热系数之比），τ 为热惯性时间常数。
    二次供回水温差 ΔT2 = γ·(二次均温 − 室外)，γ 只用二次侧温度就能辨识，不需要室温。
    于是 二次供温 = (1+γ/2)·二次均温 − γ/2·室外。

二、参数来源（两种情况的区别）
  · τ：用先验值 config.ROOM_TAU_H（可按站覆盖）。不从运行数据辨识：气候补偿下激励不足，且二次温度的测量噪声
    会让较长的滤波“看起来拟合更好”，辨识结果系统性偏大。要实测 τ 需做供温阶跃试验。
  · 有室温反馈：输出误差法辨识 α —— 把室外温度和（二次均温−室外）分别做一阶滤波，α 有闭式最小二乘解。
    不用 室温[t−1] 做回归量，因为它带测量噪声，会使结果偏差。“实测 − 模型”经指数滑动平均作为偏差校正（反馈）；
    不直接用带噪声的实测值做初值，避免控制过激。
  · 无室温反馈：α 由两个独立估计按方差倒数加权：
      ① 同类型（散热器/地暖）有室温反馈的站的 α 中位数；
      ② 本站热量表：K = 热量/(二次均温−室外)，α = 1 − K/k1，k1 = 设计散热能力 × 同类站实测/设计比值。

三、安全裕度：代表室温下限 = 住户换算下限 + z·σ（无反馈时不因“拿不准”而升温：下限不超过现行曲线下的预计室温）
    σ² = 模型误差² + 预报误差影响² + （无反馈时）α 不确定度引起的室温误差²

四、优化：每个热源内所有站一起做线性规划（预报时域内逐时）
    min Σ k1·(二次均温 − 室温) ；约束：室温动态、室温下限（软约束，缺热时各站均摊）、二次供温上下限与阀门全开能力、
    每小时变化幅度、热源供热能力（多站共享，不够时提前蓄热/均摊）、预热室温上限、末时刻稳态仍达标。
    滚动优化：每小时用新预报和（有反馈时）新室温重算，只执行第一个小时。

五、无反馈站的兜底：相对当前曲线每天最多下调 1℃；有“不热”报修不下调并上调 1℃。
"""
from __future__ import annotations

import math
import os
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
from scipy.optimize import linprog
from scipy.signal import lfilter
from scipy.sparse import coo_matrix

from ..config import LIMITS, ROOM_TAU_H, SOURCE_BY_ID, STATION_BY_ID, STATIONS
from ..sim.history import load_ratio, now_local
from ..sim.physics import build_station_model, interp_curve

CONFIG_PATH = Path(__file__).resolve().parents[1] / "heat_advice.toml"


class AdviceError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _r(v, n=2):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else round(f, n)


def load_config(path: str | os.PathLike | None = None) -> dict:
    p = Path(path or os.environ.get("HEATNET_ADVICE_CONFIG") or CONFIG_PATH)
    try:
        cfg = tomllib.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise AdviceError("NO_CONFIG", f"找不到配置文件 {p}") from None
    except tomllib.TOMLDecodeError as e:
        raise AdviceError("BAD_CONFIG", f"配置文件格式错误：{e}") from None
    try:
        c, z, lim = cfg["comfort"], cfg["confidence"], cfg["limits"]
        ok = (10 <= c["household_min_c"] <= 24 and c["preheat_max_room_c"] >= c["household_min_c"] + 2 and 0.5 <= c["household_coverage"] < 1 and z["z_feedback"] >= 0
              and z["z_openloop"] >= 0 and lim["ramp_c_per_h"] > 0 and 0 < lim["capacity_margin"] <= 1.2
              and cfg["openloop"]["max_step_down_c_per_day"] >= 0 and cfg["feedback"]["offset_tau_h"] > 0
              and all(v > 0 for v in cfg["identification"].get("tau_h_by_station", {}).values()))
    except KeyError as e:
        raise AdviceError("BAD_CONFIG", f"配置缺少 {e}") from None
    if not ok:
        raise AdviceError("BAD_CONFIG", "配置取值超出合理范围（室温下限、覆盖率、z、变化幅度、容量系数、下调幅度、τ 网格）")
    cfg["_path"] = str(p)
    return cfg


# ================================================================ 辨识
def ewma(x: np.ndarray, lam: float) -> np.ndarray:
    """y[t] = λ·y[t−1] + (1−λ)·x[t]，y[−1] = x[0]。"""
    y, _ = lfilter([1 - lam], [1, -lam], x, zi=[lam * x[0]])
    return y


def lam_of(tau_h: float) -> float:
    return math.exp(-1.0 / tau_h)


def fit_feedback(tout: np.ndarray, tm: np.ndarray, tin: np.ndarray, tau_h: float, cfg: dict) -> dict:
    """输出误差法辨识 α（见模块说明）。τ 不从运行数据辨识。"""
    warm = min(48, len(tin) // 4)                       # 丢掉滤波器的起始段
    lam = lam_of(tau_h)
    a, b = ewma(tout, lam), ewma(tm - tout, lam)
    bb = b[warm:]
    alpha = float(bb @ (tin - a)[warm:] / (bb @ bb))
    model = a + alpha * b
    resid = tin - model
    return {"alpha": alpha, "tau_h": float(tau_h), "rmse": float(np.sqrt(np.mean(resid[warm:] ** 2))),
            "bias": float(ewma(resid, lam_of(cfg["feedback"]["offset_tau_h"]))[-1]), "n": int(len(tin) - warm),
            "tin_model_last": float(model[-1])}


def tau_of(sid: str, cfg: dict) -> float:
    return float(cfg["identification"].get("tau_h_by_station", {}).get(sid, ROOM_TAU_H))


def fit_gamma(tout: np.ndarray, ts2: np.ndarray, tr2: np.ndarray) -> float:
    d = (ts2 + tr2) / 2 - tout
    return float((ts2 - tr2) @ d / (d @ d))


def fit_heat_coef(q_kw: np.ndarray, tm: np.ndarray, tout: np.ndarray) -> float:
    """K = 热量 / (二次均温 − 室外)，kW/℃（用总量之比，抵消热惯性引起的逐时波动）。"""
    return float(q_kw.sum() / (tm - tout).sum())


def estimate_openloop(K: float, k1_design: float, peers: list[dict], cfg: dict) -> dict:
    """没有室温时估计 α：同类站迁移 + 热量表，按方差倒数加权。peers: [{alpha, K, k1_design}]"""
    if not peers:
        raise AdviceError("NO_PEERS", "没有任何带室温反馈的站可供参考，无法估计无反馈站的参数")
    ol = cfg["openloop"]
    alphas = np.array([p["alpha"] for p in peers])
    a_peer = float(np.median(alphas))
    s_peer = max(float(alphas.std(ddof=1)) if len(alphas) > 1 else 2 * ol["alpha_sigma_floor"], ol["alpha_sigma_floor"])
    ratio = float(np.median([p["K"] / (1 - p["alpha"]) / p["k1_design"] for p in peers]))   # 实际/设计散热能力
    a_meter = float(np.clip(1 - K / (k1_design * ratio), 0.2, 0.9))
    s_meter = max((1 - a_meter) * ol["k1_rel_sigma"], ol["alpha_sigma_floor"])
    w1, w2 = 1 / s_peer ** 2, 1 / s_meter ** 2
    alpha = (w1 * a_peer + w2 * a_meter) / (w1 + w2)
    sigma = math.sqrt(1 / (w1 + w2) + (w1 * w2 / (w1 + w2) ** 2) * (a_peer - a_meter) ** 2)   # 两法分歧大时加大
    return {"alpha": alpha, "sigma_alpha": sigma, "alpha_peer": a_peer, "sigma_peer": s_peer, "alpha_meter": a_meter,
            "sigma_meter": s_meter, "n_peers": len(peers)}


# ================================================================ 站模型
@dataclass
class Station:
    id: str
    mode: str                   # feedback | openloop
    alpha: float
    tau_h: float
    gamma: float
    k1: float                   # kW/℃，室温每低于二次均温 1℃ 的散热功率
    bias: float
    tin0: float
    sigma_model: float
    sigma_alpha: float
    floor: float                # 住户换算下限
    info: dict = field(default_factory=dict)

    @property
    def lam(self) -> float:
        return lam_of(self.tau_h)

    def tm_of(self, ts2, tout):
        return (np.asarray(ts2, float) + self.gamma * np.asarray(tout, float) / 2) / (1 + self.gamma / 2)

    def ts2_of(self, tm, tout):
        return (1 + self.gamma / 2) * np.asarray(tm, float) - self.gamma / 2 * np.asarray(tout, float)

    def simulate(self, tm: np.ndarray, tout: np.ndarray) -> np.ndarray:
        lam, out, prev = self.lam, np.empty(len(tm)), self.tin0
        for t in range(len(tm)):
            prev = lam * prev + (1 - lam) * ((1 - self.alpha) * tout[t] + self.alpha * tm[t] + self.bias)
            out[t] = prev
        return out

    def requirement(self, tout: np.ndarray, cfg: dict, tm_cur: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """逐时代表室温下限与 σ。无反馈时不能只因为“拿不准”就升温：
        下限 = min(住户下限 + z·σ, max(现行曲线下的预计室温, 住户下限))。"""
        conf = cfg["confidence"]
        h = np.arange(1, len(tout) + 1)
        s_fc = conf["forecast_error_per_sqrt_h"] * np.sqrt(h) * (1 - self.alpha) * (1 - self.lam ** h)
        s_a = np.maximum(self.floor - tout, 0) * self.sigma_alpha / self.alpha
        sigma = np.sqrt(self.sigma_model ** 2 + s_fc ** 2 + s_a ** 2)
        z = conf["z_feedback"] if self.mode == "feedback" else conf["z_openloop"]
        req = self.floor + z * sigma
        if self.mode != "feedback":
            req = np.minimum(req, np.maximum(self.simulate(tm_cur, tout), self.floor))
        return req, sigma

    def heat_mwh(self, tm: np.ndarray, tin: np.ndarray) -> float:
        return float(self.k1 * np.maximum(tm - tin, 0).sum() / 1000)


# ================================================================ 联合优化
def optimize(stations: list[Station], tout: np.ndarray, req: list[np.ndarray], ts2_lo: list[np.ndarray],
             ts2_hi: list[np.ndarray], ts2_prev: list[float], cfg: dict, limit_kw: float | None = None,
             tin_max: list[np.ndarray] | None = None) -> dict:
    """一个热源内的多站联合线性规划。返回各站逐时二次均温、室温，以及缺热/超限量。"""
    N, H = len(stations), len(tout)
    ramp = cfg["limits"]["ramp_c_per_h"]
    # 变量：每站 [tm×H, tin×H, 缺温 s×H, 升降超限 r×H, |Δts2| d×H, 超温 u×H]，最后：最大缺温 smax、超热源能力 p×H
    per = 6 * H
    preheat = cfg["comfort"]["preheat_max_room_c"]
    n = N * per + 1 + H
    i_smax, i_p = N * per, N * per + 1
    c = np.zeros(n)
    bounds: list = [(0, None)] * n
    ri, ci, vv, lo_ub = [], [], [], []
    ei, ec, ev, eb = [], [], [], []

    def ub(cols, vals, rhs):
        r = len(lo_ub)
        ri.extend([r] * len(cols))
        ci.extend(cols)
        vv.extend(vals)
        lo_ub.append(rhs)

    def eq(cols, vals, rhs):
        r = len(eb)
        ei.extend([r] * len(cols))
        ec.extend(cols)
        ev.extend(vals)
        eb.append(rhs)

    for i, s in enumerate(stations):
        o = i * per
        tm, tin, sl, rs, d, u = (o + k * H for k in range(6))
        lam, a, g = s.lam, s.alpha, 1 + s.gamma / 2
        tm_lo, tm_hi = s.tm_of(ts2_lo[i], tout), s.tm_of(ts2_hi[i], tout)
        tm_lo = np.minimum(tm_lo, tm_hi)
        for t in range(H):
            bounds[tm + t] = (float(tm_lo[t]), float(tm_hi[t]))
            bounds[tin + t] = (None, None)
            c[tm + t] += s.k1
            c[tin + t] -= s.k1
            c[sl + t] = 200 * s.k1
            c[rs + t] = 20 * s.k1
            c[d + t] = 0.05 * s.k1                     # 轻微平滑，避免逐时来回跳
            c[u + t] = 1000 * s.k1
            # 预热上限：不能为了扛寒潮把室温烧得过高（现行曲线本来就更热的时段以现行为限）
            ub([tin + t, u + t], [1, -1], max(preheat, float(tin_max[i][t]) if tin_max is not None else preheat))
            rhs = (1 - lam) * ((1 - a) * tout[t] + s.bias)
            if t == 0:
                eq([tin, tm], [1, -(1 - lam) * a], rhs + lam * s.tin0)
            else:
                eq([tin + t, tin + t - 1, tm + t], [1, -lam, -(1 - lam) * a], rhs)
            ub([tin + t, sl + t], [-1, -1], -float(req[i][t]))
            ub([sl + t, i_smax], [1, -1], 0.0)
            # 二次供温逐时变化：Δts2 = g·Δtm − γ/2·Δtout
            if t == 0:
                cols, vals, const = [tm], [g], -s.gamma / 2 * tout[0] - ts2_prev[i]
            else:
                cols, vals, const = [tm + t, tm + t - 1], [g, -g], -s.gamma / 2 * (tout[t] - tout[t - 1])
            for sign in (1, -1):
                ub(cols + [rs + t], [sign * v for v in vals] + [-1], ramp - sign * const)
                ub(cols + [d + t], [sign * v for v in vals] + [-1], -sign * const)
        # 末时刻按稳态仍须达标，避免在时域末尾靠热惯性“白拿”热量
        ub([tm + H - 1, sl + H - 1], [-a, -1], -(float(req[i][-1]) - (1 - a) * tout[-1] - s.bias))
    c[i_smax] = 200 * sum(s.k1 for s in stations)
    for t in range(H):
        if limit_kw is None:
            bounds[i_p + t] = (0, 0)
            continue
        c[i_p + t] = 2000
        cols, vals = [], []
        for i, s in enumerate(stations):
            cols += [i * per + t, i * per + H + t]
            vals += [s.k1, -s.k1]
        ub(cols + [i_p + t], vals + [-1], limit_kw)

    res = linprog(c, A_ub=coo_matrix((vv, (ri, ci)), shape=(len(lo_ub), n)), b_ub=lo_ub,
                  A_eq=coo_matrix((ev, (ei, ec)), shape=(len(eb), n)), b_eq=eb, bounds=bounds, method="highs")
    if not res.success:
        raise AdviceError("INFEASIBLE", f"优化无可行解：{res.message}")
    x = res.x
    out = []
    for i, s in enumerate(stations):
        o = i * per
        out.append({"tm": x[o:o + H], "tin": x[o + H:o + 2 * H], "shortfall": x[o + 2 * H:o + 3 * H]})
    return {"stations": out, "over_limit_kw": x[i_p:i_p + H]}


# ================================================================ 服务
class HeatAdviceService:
    def __init__(self, store, engine, ops, md):
        self.store, self.engine, self.ops, self.md = store, engine, ops, md
        self.models = {s.id: build_station_model(s) for s in STATIONS}

    # ---------------- 数据 ----------------
    def _window(self, sid: str, days: int, end=None):
        df = self.store.stations[sid]
        end = end or now_local()
        df = df[(df.index >= end - timedelta(days=days)) & (df.index < end)]
        if "season" in df.columns and len(df):
            df = df[df["season"] == df["season"].iloc[-1]]
        return df

    def _floor(self, sid: str, cfg: dict) -> float:
        c = cfg["comfort"]
        d = [self.md.room_temp(x, 0.0) for x in self.md.customers.values()
             if x["station_id"] == sid and x["account"]["status"] != "报停"] if self.md is not None else []
        spread = -float(np.quantile(d, 1 - c["household_coverage"])) if d else c["default_spread_c"]
        return c["household_min_c"] + max(spread, 0.0)

    def _deltas(self, sid: str) -> np.ndarray:
        d = [self.md.room_temp(x, 0.0) for x in self.md.customers.values()
             if x["station_id"] == sid and x["account"]["status"] != "报停"] if self.md is not None else []
        return np.array(d or [0.0])

    def _complaints(self, sid: str, cfg: dict) -> int:
        if self.ops is None:
            return 0
        since = now_local() - timedelta(hours=cfg["limits"]["complaint_window_h"])
        return sum(1 for w in self.ops.workorders.values()
                   if w["station_id"] == sid and w["type"] == "不热"
                   and datetime.fromisoformat(w["created_at"]).replace(tzinfo=None) >= since)

    def has_sensor(self, sid: str, cfg: dict, df) -> tuple[bool, str]:
        if sid in cfg["sensors"]["no_room_sensor"]:
            return False, "配置为无室温采集"
        last = df["tin"].iloc[-48:]
        cover = float(np.isfinite(last.to_numpy(float)).mean()) if len(last) else 0.0
        if cover < cfg["identification"]["min_tin_coverage"]:
            return False, f"最近 48h 室温有效比例仅 {cover:.0%}"
        return True, "有室温反馈"

    # ---------------- 建模 ----------------
    def fit_all(self, cfg: dict, end=None, force: str | None = None) -> dict[str, dict]:
        """每站辨识。force = 'openloop' / 'feedback' 时按指定情况处理全部站（回测用）。"""
        data = {}
        for s in STATIONS:
            df = self._window(s.id, cfg["identification"]["fit_days"], end)
            df = df.dropna(subset=["tout", "ts2", "tr2", "heat_mw"])
            if len(df) < 72:
                raise AdviceError("NO_DATA", f"{s.name} 可用历史数据不足 72 小时")
            tout, ts2, tr2 = (df[k].to_numpy(float) for k in ("tout", "ts2", "tr2"))
            tm = (ts2 + tr2) / 2
            q = df["q2_mw"].to_numpy(float) if "q2_mw" in df else df["heat_mw"].to_numpy(float)
            q = np.where(np.isfinite(q), q, df["heat_mw"].to_numpy(float))
            info = {"df": df, "tout": tout, "tm": tm, "gamma": fit_gamma(tout, ts2, tr2),
                    "K": fit_heat_coef(q * 1000, tm, tout), "k1_design": self.models[s.id].k1}
            ok, why = self.has_sensor(s.id, cfg, df)
            if force == "openloop":
                ok, why = False, "按无室温反馈处理"
            elif force == "feedback":
                ok, why = True, "按有室温反馈处理"
            info.update(sensor=ok, sensor_note=why)
            if ok or force == "openloop":
                tin = df["tin"].to_numpy(float)
                m = np.isfinite(tin)
                info["fit"] = fit_feedback(tout[m], tm[m], tin[m], tau_of(s.id, cfg), cfg)
            data[s.id] = info
        return data

    def build(self, sid: str, data: dict, cfg: dict, mode: str, exclude_self: bool = True) -> Station:
        s, info = STATION_BY_ID[sid], data[sid]
        K = info["K"]
        floor = self._floor(sid, cfg)
        if mode == "feedback":
            f = info["fit"]
            return Station(sid, "feedback", f["alpha"], f["tau_h"], info["gamma"], K / (1 - f["alpha"]), f["bias"],
                           f["tin_model_last"] + f["bias"], max(f["rmse"], cfg["confidence"]["sigma_min_c"]), 0.0, floor,
                           {"rmse": f["rmse"], "n": f["n"]})
        # 无反馈：只从“其他有室温的站”借信息；本站室温一律不用
        peers_all = [(o, data[o]) for o in data if (o != sid or not exclude_self) and "fit" in data[o]
                     and o not in cfg["sensors"]["no_room_sensor"]]
        same = [(o, d) for o, d in peers_all if STATION_BY_ID[o].system == s.system]
        use = same if len(same) >= 2 else peers_all
        est = estimate_openloop(K, info["k1_design"], [{"alpha": d["fit"]["alpha"], "K": d["K"], "k1_design": d["k1_design"]}
                                                       for _, d in use], cfg)
        tau = tau_of(sid, cfg)
        lam = lam_of(tau)
        model = ewma(info["tout"], lam) + est["alpha"] * ewma(info["tm"] - info["tout"], lam)
        smodel = max(float(np.median([d["fit"]["rmse"] for _, d in use])), cfg["confidence"]["sigma_min_c"])
        return Station(sid, "openloop", est["alpha"], tau, info["gamma"], K / (1 - est["alpha"]), 0.0, float(model[-1]),
                       smodel, est["sigma_alpha"], floor, {**est, "peers": [o for o, _ in use]})

    # ---------------- 现行曲线与边界 ----------------
    def _current(self, sid: str):
        es = self.engine.st[sid]
        return es.curve, es.mode, es.ts2_fixed

    def bounds_for(self, sid: str, tout: np.ndarray, ts2_cur: np.ndarray, mode: str, complaints: int,
                   cfg: dict, offset_ref: float = 0.0) -> tuple[np.ndarray, np.ndarray, list[str]]:
        """二次供温上下限：系统限值、阀门全开能力、无反馈的逐日下调限制、报修保护。"""
        s, m = STATION_BY_ID[sid], self.models[sid]
        lo_s, hi_s = LIMITS[s.system]["ts2"]
        src = SOURCE_BY_ID[s.source_id]
        ts1 = interp_curve(tout, src.curve) - 0.6 * s.dp_drop
        dpr = m.dp_ratio(load_ratio(tout))
        cap = np.asarray(m.solve(ts1, tout, np.ones_like(tout), dpr)["ts2"], float)
        lo = np.full(len(tout), lo_s)
        hi = np.minimum(hi_s, cap)
        notes = []
        if mode == "openloop":
            days = 1 + np.arange(len(tout)) // 24
            lo = np.maximum(lo, ts2_cur + offset_ref - cfg["openloop"]["max_step_down_c_per_day"] * days)
        if complaints:
            raise_c = cfg["openloop"]["complaint_raise_c"] if mode == "openloop" else 0.0
            lo = np.maximum(lo, ts2_cur + raise_c)
            notes.append(f"近 {cfg['limits']['complaint_window_h']}h 有 {complaints} 件“不热”报修：本次不下调"
                         + (f"，并上调 {raise_c:g}℃" if raise_c else "") + "，请现场核实")
        if np.any(cap < hi_s - 1e-6) and np.any(cap <= ts2_cur):
            notes.append("阀门全开时二次供温仍达不到现行曲线要求：一次侧资用压差或供温不足")
        lo = np.minimum(lo, hi)
        return lo, hi, notes

    # ---------------- 建议 ----------------
    def forecast_tout(self, horizon: int) -> tuple[list[str], np.ndarray]:
        from .weather_svc import weather_report
        rows = weather_report(self.store, horizon)["data"]["forecast_hourly"][:horizon]
        return [r["ts"] for r in rows], np.array([r["tout"] for r in rows], float)

    def advise(self, scope: str = "NET", horizon: int = 24, mode: str = "auto", sources=None,
               source_limit_mw: dict | None = None, forecast: tuple[list[str], np.ndarray] | None = None) -> dict:
        if mode not in ("auto", "openloop"):
            raise AdviceError("BAD_MODE", "mode 须为 auto（按各站实际）或 openloop（全部按无室温反馈）")
        if not 6 <= horizon <= 72:
            raise AdviceError("BAD_HORIZON", "horizon 须为 6–72 小时")
        cfg = load_config()
        wanted = [s for s in STATIONS if (sources is None or s.source_id in sources)
                  and (scope == "NET" or scope in (s.id, s.source_id))]
        if not wanted:
            raise AdviceError("BAD_SCOPE", "范围内没有热力站")
        labels, tout = forecast or self.forecast_tout(horizon)
        data = self.fit_all(cfg)
        results, source_rows = {}, []
        for src_id in sorted({s.source_id for s in wanted}):
            group = [s for s in STATIONS if s.source_id == src_id]      # 热源能力按全部站联合分配
            built, req, sig, lo, hi, prev, cur, tmax, notes = [], [], [], [], [], [], [], [], {}
            for s in group:
                md_ = "feedback" if mode == "auto" and data[s.id]["sensor"] else "openloop"
                st = self.build(s.id, data, cfg, md_)
                curve, ctl_mode, ts2_fixed = self._current(s.id)
                ts2_cur = interp_curve(tout, curve) if ctl_mode != "fixed" else np.full(horizon, ts2_fixed)
                lb, ub_, nt = self.bounds_for(s.id, tout, np.asarray(ts2_cur, float), md_, self._complaints(s.id, cfg), cfg)
                if ctl_mode != "curve":
                    nt.append(f"当前为{'手动阀位' if ctl_mode == 'manual' else '定供温'}模式，建议值需切回气候补偿后生效")
                rq, sg = st.requirement(tout, cfg, st.tm_of(np.minimum(ts2_cur, ub_), tout))
                if md_ == "openloop":
                    gap = abs(st.info["alpha_peer"] - st.info["alpha_meter"]) * float(np.mean(st.tm_of(ts2_cur, tout) - tout))
                    if gap > 0.8:
                        nt.append(f"两种独立估计分歧较大（相当于室温 {gap:.1f}℃），建议优先装室温采集器或入户抽测")
                built.append(st)
                req.append(rq)
                sig.append(sg)
                tmax.append(st.simulate(st.tm_of(np.minimum(ts2_cur, ub_), tout), tout))
                lo.append(lb)
                hi.append(ub_)
                cur.append(np.asarray(ts2_cur, float))
                prev.append(float(self.engine.snapshot["stations"][s.id].get("ts2_set") or ts2_cur[0]))
                notes[s.id] = nt
            src = SOURCE_BY_ID[src_id]
            limit_mw = (source_limit_mw or {}).get(src_id, src.capacity_mw * cfg["limits"]["capacity_margin"])
            limit_kw = limit_mw * 1000 / cfg["limits"]["loss_factor"]
            sol = optimize(built, tout, req, lo, hi, prev, cfg, limit_kw, tmax)
            tot_rec, tot_cur = np.zeros(horizon), np.zeros(horizon)
            for st, rq, sg, r, c_ts2, nt_id, hi_ in zip(built, req, sig, sol["stations"], cur, [s.id for s in group], hi):
                tm_cur = st.tm_of(np.minimum(c_ts2, hi_), tout)
                tin_cur = st.simulate(tm_cur, tout)
                q_rec = st.k1 * np.maximum(r["tm"] - r["tin"], 0) / 1000
                q_cur = st.k1 * np.maximum(tm_cur - tin_cur, 0) / 1000
                tot_rec += q_rec
                tot_cur += q_cur
                ts2 = st.ts2_of(r["tm"], tout)
                results[st.id] = (st, rq, sg, r, c_ts2, tin_cur, q_rec, q_cur, ts2, notes[nt_id])
            source_rows.append({"source_id": src_id, "limit_mw": _r(limit_mw, 1),
                                "peak_recommended_mw": _r(tot_rec.max() * cfg["limits"]["loss_factor"], 2),
                                "peak_current_mw": _r(tot_cur.max() * cfg["limits"]["loss_factor"], 2),
                                "over_limit_h": int((sol["over_limit_kw"] > 1).sum())})

        stations = []
        for s in wanted:
            st, rq, sg, r, c_ts2, tin_cur, q_rec, q_cur, ts2, nt = results[s.id]
            curve = self._current(s.id)[0]
            k = min(6, horizon)
            shift = float(np.mean(ts2[:k] - c_ts2[:k]))
            shift_c = float(np.clip(shift, -LIMITS["curve_point_step"], LIMITS["curve_point_step"]))
            lo_s, hi_s = LIMITS[s.system]["ts2"]
            new_curve = [[t, round(float(np.clip(v + shift_c, lo_s, hi_s)), 1)] for t, v in curve]
            short = float(r["shortfall"].max())
            if short > 0.2:
                nt = nt + [f"受供热能力、阀门开度或升温速度限制，最多低于室温下限 {short:.1f}℃"]
            heat_rec, heat_cur = float(q_rec.sum()), float(q_cur.sum())
            stations.append({
                "station_id": s.id, "name": s.name, "source_id": s.source_id, "system": s.system, "mode": st.mode,
                "sensor_note": "按请求以无室温反馈处理" if mode == "openloop" else self.has_sensor(s.id, cfg, self._window(s.id, 3))[1],
                "model": {"alpha": _r(st.alpha, 3), "tau_h": _r(st.tau_h, 1), "gamma": _r(st.gamma, 3),
                          "sigma_alpha": _r(st.sigma_alpha, 3), "bias_c": _r(st.bias), **{
                              k2: (v if isinstance(v, (list, tuple, bool, int)) else _r(v, 3)) for k2, v in st.info.items()}},
                "household_floor_c": _r(st.floor, 1), "margin_c": _r(float(np.mean(rq)) - st.floor, 2),
                "tin_now_est": _r(st.tin0, 1),
                "ts2_now_current": _r(c_ts2[0], 1), "ts2_now_recommended": _r(ts2[0], 1),
                "shift_next6h_c": _r(shift, 1), "current_curve": curve, "suggested_curve": new_curve,
                "heat_current_mwh": _r(heat_cur, 1), "heat_recommended_mwh": _r(heat_rec, 1),
                "saving_pct": _r((1 - heat_rec / heat_cur) * 100, 1) if heat_cur > 0 else None,
                "tin_min_current": _r(tin_cur.min(), 1), "tin_min_recommended": _r(r["tin"].min(), 1),
                "notes": nt,
                "hourly": [{"ts": labels[t], "tout": _r(tout[t], 1), "ts2_current": _r(c_ts2[t], 1), "ts2": _r(ts2[t], 1),
                            "tin": _r(r["tin"][t]), "tin_low": _r(r["tin"][t] - (rq[t] - st.floor)),
                            "tin_current": _r(tin_cur[t]), "tin_floor": _r(rq[t])} for t in range(horizon)],
            })
        hc = sum(x["heat_current_mwh"] for x in stations)
        hr = sum(x["heat_recommended_mwh"] for x in stations)
        n_fb = sum(1 for x in stations if x["mode"] == "feedback")
        lower = sum(1 for x in stations if x["shift_next6h_c"] < -0.3)
        upper = sum(1 for x in stations if x["shift_next6h_c"] > 0.3)
        summary = (f"未来 {horizon}h：{len(stations)} 个站（{n_fb} 个有室温反馈、{len(stations) - n_fb} 个无）建议供热量 "
                   f"{hc:.0f} → {hr:.0f} MWh（{(1 - hr / hc) * 100:+.1f}% 节省）；近 6 小时 {lower} 个站下调、{upper} 个站上调二次供温")
        return {
            "summary": summary, "scope": scope, "horizon_h": horizon, "mode": mode,
            "totals": {"heat_current_mwh": _r(hc, 1), "heat_recommended_mwh": _r(hr, 1),
                       "saving_pct": _r((1 - hr / hc) * 100, 1) if hc > 0 else None,
                       "feedback": n_fb, "openloop": len(stations) - n_fb},
            "sources": source_rows, "stations": stations, "tout": [_r(x, 1) for x in tout], "ts": labels,
            "assumptions": [
                f"住户室温下限 {cfg['comfort']['household_min_c']:g}℃、覆盖 {cfg['comfort']['household_coverage']:.0%} 住户；"
                "住户与站代表室温的偏差取自台账估算模型（演示数据）",
                f"安全裕度、预报误差、无反馈参数不确定度、每小时/每日调整幅度为假设值（{Path(cfg['_path']).name}）",
                "短时域的节热量含建筑蓄热的借还，长期节能幅度以回测为准",
                "建议只是参考：下发须走调控草案、安全校验和审批流程",
            ],
            "method": "各热源内多站联合线性规划（scipy HiGHS）：室温一阶惯性模型 + 机会约束室温下限 + 二次供温/阀门能力/变化幅度/"
                      "热源能力约束，目标为供热量最小；有室温反馈的站用输出误差法辨识并做偏差校正，无反馈的站用同类站迁移与热量表估计",
        }

    # ---------------- 留一验证：无反馈估计有多准 ----------------
    def loo_check(self, cfg: dict | None = None, data: dict | None = None) -> list[dict]:
        """对每个有室温的站，假装没有室温，只用其他站和本站热量表估计 α，与用室温辨识的 α 对比。"""
        cfg = cfg or load_config()
        data = data or self.fit_all(cfg)
        rows = []
        for sid, info in data.items():
            if "fit" not in info or not info["sensor"]:
                continue
            st = self.build(sid, data, cfg, "openloop")
            a = info["fit"]["alpha"]
            rise = float(np.mean(info["tm"] - info["tout"]))
            rows.append({"station_id": sid, "alpha_measured": _r(a, 3), "alpha_estimated": _r(st.alpha, 3),
                         "alpha_peer": _r(st.info["alpha_peer"], 3), "alpha_meter": _r(st.info["alpha_meter"], 3),
                         "tin_error_c": _r((st.alpha - a) * rise, 2),
                         "tin_error_peer_only_c": _r((st.info["alpha_peer"] - a) * rise, 2),
                         "predicted_sigma_c": _r(st.sigma_alpha * rise, 2)})
        return rows

    # ---------------- 回测 ----------------
    def backtest(self, days: int = 14, horizon: int = 24, sources=None, seed: int = 1, disturbance_c: float = 0.25,
                 plant_tau_h: float | None = None, cfg: dict | None = None) -> dict:
        """滚动回测：在仿真“真实对象”（机理模型 + 热惯性 + 未建模扰动 + 传感器噪声）上逐时闭环运行。
        参数只用回测窗口之前的数据辨识。四种策略：现行曲线；有室温反馈；无室温反馈；有反馈但不用预报。"""
        if not 3 <= days <= 30:
            raise AdviceError("BAD_DAYS", "days 须为 3–30")
        cfg = cfg or load_config()
        stations = [s for s in STATIONS if sources is None or s.source_id in sources]
        end = now_local().replace(minute=0, second=0, microsecond=0)
        start = end - timedelta(days=days)
        T = days * 24
        data_fb = self.fit_all(cfg, end=start, force="feedback")
        data_ol = self.fit_all(cfg, end=start, force="openloop")
        tout_all = {}
        for s in stations:
            df = self.store.stations[s.id]
            v = df[(df.index >= start) & (df.index < end)]["tout"].to_numpy(float)
            if len(v) < T - 2:
                raise AdviceError("NO_DATA", "回测窗口内历史数据不足")
            tout_all[s.id] = np.pad(v[:T], (0, max(0, T - len(v))), mode="edge")
        tout = tout_all[stations[0].id]
        rng = np.random.default_rng(seed)
        err = rng.normal(0, cfg["confidence"]["forecast_error_per_sqrt_h"], (T, horizon)).cumsum(axis=1)
        dist = {}
        for s in stations:                                  # 日照、内热源等未建模扰动：AR(1)
            e = rng.normal(0, disturbance_c * math.sqrt(1 - 0.9 ** 2), T)
            dist[s.id] = lfilter([1], [1, -0.9], e)
        noise = {s.id: rng.normal(0, 0.12, T) for s in stations}
        lam_true = lam_of(plant_tau_h or ROOM_TAU_H)          # 与控制器假设的 τ 不同时，即检验模型失配
        lam_f = lam_of(cfg["feedback"]["offset_tau_h"])

        def plant(sid: str, ts2: float, to: float) -> tuple[float, float]:
            """真实对象稳态：给定二次供温和室外温度 → (稳态室温, 供热 kW)。"""
            m = self.models[sid]
            s = STATION_BY_ID[sid]
            ts1 = float(interp_curve(to, SOURCE_BY_ID[s.source_id].curve)) - 0.6 * s.dp_drop
            cap = float(m.solve(ts1, to, 1.0, float(m.dp_ratio(load_ratio(to))))["ts2"])
            ts2 = min(ts2, cap)
            c2 = float(m.c2())
            q = max((ts2 - to) / (1 / m.k1 + 1 / m.k2 + 1 / (2 * c2)), 0.0)
            return to + q / m.k2, q

        curves = {s.id: self._current(s.id)[0] for s in stations}
        policies = ("current", "feedback", "openloop", "feedback_nofc")
        out = {}
        for pol in policies:
            sim = {s.id: {"tin": np.empty(T), "q": np.empty(T), "ts2": np.empty(T)} for s in stations}
            state, prev_ts2, offset_ref, day_off, model = {}, {}, {}, {}, {}
            built, offset = {}, {}
            data = data_ol if pol == "openloop" else data_fb
            for s in stations:
                built[s.id] = self.build(s.id, data, cfg, "openloop" if pol == "openloop" else "feedback") \
                    if pol != "current" else None
                c0 = float(interp_curve(tout[0], curves[s.id]))
                t0 = plant(s.id, c0, float(tout[0]))[0]
                state[s.id], prev_ts2[s.id] = t0, c0
                offset[s.id] = built[s.id].bias if pol != "current" else 0.0
                offset_ref[s.id], day_off[s.id], model[s.id] = 0.0, [], t0
            for t in range(T):
                applied = {}
                if pol == "current":
                    for s in stations:
                        applied[s.id] = float(interp_curve(tout[t], curves[s.id]))
                else:
                    for src_id in sorted({s.source_id for s in stations}):
                        group = [s for s in stations if s.source_id == src_id]
                        fc = tout[t] + err[t]                   # 本小时发布的逐时预报
                        fc[0] = tout[t]
                        if pol == "feedback_nofc":
                            fc = np.full(horizon, tout[t])
                        req, lo, hi, prev, sts, tmax = [], [], [], [], [], []
                        for s in group:
                            st = built[s.id]
                            if st.mode == "feedback":           # 反馈：模型状态 + 滤波后的“实测−模型”偏差
                                st.bias = offset[s.id]
                                st.tin0 = model[s.id] + offset[s.id]
                            ts2_cur = np.asarray(interp_curve(fc, curves[s.id]), float)
                            lb, ub_, _ = self.bounds_for(s.id, fc, ts2_cur, st.mode, 0, cfg, offset_ref[s.id])
                            sts.append(st)
                            tm_cur = st.tm_of(np.minimum(ts2_cur, ub_), fc)
                            req.append(st.requirement(fc, cfg, tm_cur)[0])
                            tmax.append(st.simulate(tm_cur, fc))
                            lo.append(lb)
                            hi.append(ub_)
                            prev.append(prev_ts2[s.id])
                        src = SOURCE_BY_ID[src_id]
                        limit = src.capacity_mw * cfg["limits"]["capacity_margin"] * 1000 / cfg["limits"]["loss_factor"]
                        sol = optimize(sts, fc, req, lo, hi, prev, cfg, limit, tmax)
                        for s, st, r in zip(group, sts, sol["stations"]):
                            applied[s.id] = float(st.ts2_of(r["tm"][0], fc[0]))
                for s in stations:
                    sid = s.id
                    ss, q = plant(sid, applied[sid], float(tout[t]))
                    new = lam_true * state[sid] + (1 - lam_true) * (ss + dist[sid][t])
                    if pol != "current":
                        st = built[sid]
                        tm = float(st.tm_of(applied[sid], tout[t]))
                        if st.mode == "feedback":               # 模型输出（不看实测）递推，实测与它之差用于偏差校正
                            model[sid] = st.lam * model[sid] + (1 - st.lam) * ((1 - st.alpha) * tout[t] + st.alpha * tm)
                            offset[sid] = lam_f * offset[sid] + (1 - lam_f) * (new + noise[sid][t] - model[sid])
                        else:                                   # 无反馈：按模型递推估计室温
                            st.tin0 = st.lam * st.tin0 + (1 - st.lam) * ((1 - st.alpha) * tout[t] + st.alpha * tm)
                            day_off[sid].append(applied[sid] - float(interp_curve(tout[t], curves[sid])))
                            if len(day_off[sid]) == 24:         # 每天按当日实际执行的平均偏移更新下调基准
                                offset_ref[sid] = float(np.mean(day_off[sid]))
                                day_off[sid] = []
                    state[sid] = new
                    prev_ts2[sid] = applied[sid]
                    sim[sid]["tin"][t], sim[sid]["q"][t], sim[sid]["ts2"][t] = new, q, applied[sid]
            out[pol] = sim
        return self._summarize(out, stations, cfg, start, end, tout)

    def _summarize(self, out: dict, stations: list, cfg: dict, start, end, tout: np.ndarray) -> dict:
        hmin = cfg["comfort"]["household_min_c"]
        rows, totals = [], {}
        deltas = {s.id: self._deltas(s.id) for s in stations}
        floors = {s.id: self._floor(s.id, cfg) for s in stations}
        actual = {s.id: s.id not in cfg["sensors"]["no_room_sensor"] for s in stations}

        def metrics(pol: str, sid: str) -> dict:
            x = out[pol][sid]
            tin = x["tin"][24:]                                # 第一天是过渡期
            cold = float(np.mean([(tin + d < hmin).mean() for d in deltas[sid]]))
            return {"heat_gj": float(x["q"][24:].sum() * 3.6 / 1000), "tin_mean": float(tin.mean()),
                    "tin_min": float(tin.min()), "below_floor_h": int((tin < floors[sid] - 0.05).sum()),
                    "household_cold_pct": cold * 100}

        per = {pol: {s.id: metrics(pol, s.id) for s in stations} for pol in out}
        base = per["current"]
        for s in stations:
            row = {"station_id": s.id, "name": s.name, "has_sensor": actual[s.id], "household_floor_c": _r(floors[s.id], 1)}
            for pol in out:
                m = per[pol][s.id]
                row[pol] = {**{k: _r(v, 1 if k != "tin_min" else 2) for k, v in m.items()},
                            "saving_pct": _r((1 - m["heat_gj"] / base[s.id]["heat_gj"]) * 100, 1)}
            row["sensor_value_gj_day"] = _r((per["openloop"][s.id]["heat_gj"] - per["feedback"][s.id]["heat_gj"])
                                            / (len(out["current"][s.id]["q"]) / 24 - 1), 1)
            rows.append(row)

        def total(pick) -> dict:
            heat = sum(per[pick(s.id)][s.id]["heat_gj"] for s in stations)
            hb = sum(base[s.id]["heat_gj"] for s in stations)
            w = np.array([s.area for s in stations], float)
            return {"heat_gj": _r(heat, 0), "saving_pct": _r((1 - heat / hb) * 100, 1),
                    "household_cold_pct": _r(np.average([per[pick(s.id)][s.id]["household_cold_pct"] for s in stations], weights=w), 2),
                    "tin_mean": _r(np.average([per[pick(s.id)][s.id]["tin_mean"] for s in stations], weights=w), 2)}

        for pol in out:
            totals[pol] = total(lambda _sid, p=pol: p)
        totals["configured"] = total(lambda sid: "feedback" if actual[sid] else "openloop")
        ideal = sum(float((self.models[s.id].k2 * np.maximum(floors[s.id] - tout[24:], 0)).sum()) * 3.6 / 1000 for s in stations)
        ideal_pct = _r((1 - ideal / sum(base[s.id]["heat_gj"] for s in stations)) * 100, 1)
        rows.sort(key=lambda r: -(r["sensor_value_gj_day"] or 0))
        return {"from": start.strftime("%m-%d %H:%M"), "to": end.strftime("%m-%d %H:%M"), "days": int((end - start).days),
                "totals": totals, "ideal_saving_pct": ideal_pct, "stations": rows,
                "notes": ["回测对象是仿真器的机理模型（加热惯性、日照/内热源类扰动、传感器噪声），与辨识模型同一结构，"
                          "结果偏乐观；实际节能量须以上线后的对照试验为准",
                          "指标扣除了第一天过渡期；“住户低于下限”按各户相对站代表室温的偏差估算",
                          "“按实际配置”= 有室温的站用反馈策略，无室温的站用无反馈策略"]}
