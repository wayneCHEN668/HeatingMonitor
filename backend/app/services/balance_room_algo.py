"""抽样室温 → 单元回温偏移（纯函数，docs/二网平衡设计.md 第 9 节）。

回温是高频控制量，低频的抽样室温只用来修正各单元的回温目标：
  1. 户间标准差 σ_w 由本批数据的单元内离差合并估计（自由度不足时用默认值）；
  2. 单元室温做经验贝叶斯收缩：样本越少，越不相信它与全站均值的差异；
  3. 单元热特征 r = UA / L = (室温 − 室外) / LMTD(供温, 回温, 室温)，只由建筑和散热器决定，与天气、流量无关；
  4. 按当前供温、室外温度，解出“各单元室温相等”所需的回温，减均值即为偏移。
"""
from __future__ import annotations

import math
import statistics as st

from scipy.optimize import brentq
from scipy.stats import chi2

DEFAULT_SIGMA_W = 1.2        # 户间室温标准差的默认值 ℃（本批数据不足以估计时用）
MIN_SIGMA_W = 0.3
MIN_DF = 10                  # 单元内自由度达到这一数目才用本批数据估计 σ_w
COMFORT_MIN_C = 18.0
OFFSET_LIMIT = 5.0
EPS = 0.05


def lmtd(tg: float, tr: float, t: float) -> float:
    """散热器对数平均温差。要求 tg > tr > t。"""
    return (tg - tr) / math.log((tg - t) / (tr - t))


def pooled_sigma(groups: dict[str, list[float]]) -> tuple[float, str, int]:
    """单元内离差合并估计 σ_w。返回 (σ_w, data|default, 自由度)。"""
    df = sum(len(v) - 1 for v in groups.values() if len(v) > 1)
    if df < MIN_DF:
        return DEFAULT_SIGMA_W, "default", df
    ss = sum(sum((x - st.fmean(v)) ** 2 for x in v) for v in groups.values() if len(v) > 1)
    return max(math.sqrt(ss / df), MIN_SIGMA_W), "data", df


def summarize(groups: dict[str, list[float]]) -> dict:
    """单元室温的分布：扣除抽样噪声后的单元间标准差（95% 近似区间）与收缩后的单元估计。"""
    means = {k: st.fmean(v) for k, v in groups.items() if v}
    if not means:
        return {"n_units": 0, "n_households": 0, "units": {}}
    sigma, source, df = pooled_sigma(groups)
    noise = {k: sigma ** 2 / len(groups[k]) for k in means}
    mean = st.fmean(means.values())
    n = len(means)
    var = st.variance(means.values()) if n > 1 else 0.0
    noise_mean = st.fmean(noise.values())
    between = max(var - noise_mean, 0.0)
    units = {}
    for k, m in means.items():
        lam = between / (between + noise[k]) if between + noise[k] > 0 else 1.0
        units[k] = {"n": len(groups[k]), "mean": m, "lam": lam, "est": mean + lam * (m - mean),
                    "se": math.sqrt(noise[k])}
    ci = (None, None)
    if n > 1:
        ci = tuple(math.sqrt(max(var * (n - 1) / chi2.ppf(q, n - 1) - noise_mean, 0.0)) for q in (0.975, 0.025))
    readings = [x for v in groups.values() for x in v]
    return {"n_units": n, "n_households": len(readings), "sigma_w": sigma, "sigma_w_source": source, "df": df,
            "mean": mean, "observed_std": math.sqrt(var), "between_std": math.sqrt(between), "ci_low": ci[0],
            "ci_high": ci[1], "lam_mean": st.fmean(u["lam"] for u in units.values()),
            "min_reading": min(readings), "below_comfort": sum(x < COMFORT_MIN_C for x in readings), "units": units}


def signature(tg: float, tr: float, room: float, tout: float) -> float | None:
    """单元热特征 r = UA / L；读数不满足 tg > tr > 室温 > 室外时返回 None。"""
    if not (tg > tr + EPS and tr > room + EPS and room > tout + 1.0):
        return None
    return (room - tout) / lmtd(tg, tr, room)


def target_return(r: float, tg: float, tout: float, room: float) -> float:
    """室温要到 room，回温应为多少。超出可达范围时返回边界（略高于室温 / 略低于供温）。"""
    need = (room - tout) / r
    lo, hi = room + 1e-6, tg - 1e-6
    if need >= lmtd(tg, hi, room):
        return hi
    if need <= lmtd(tg, lo, room):          # 回温贴近室温时对数温差趋零很慢，须单独处理
        return lo
    return brentq(lambda x: lmtd(tg, x, room) - need, lo, hi)


def offsets_for(signatures: dict[str, float], tg: dict[str, float], tout: float, mean_tr: float,
                limit: float = OFFSET_LIMIT) -> tuple[dict[str, float], float | None, dict[str, bool]]:
    """当前工况下让各单元室温相等的回温偏移。
    共同室温取“所需回温的均值 = 当前平均回温”时的值，因此换天气后不需要重新测室温。
    返回 (偏移, 共同室温, 是否被限幅)。"""
    keys = [k for k in signatures if k in tg]
    if len(keys) < 2:
        return {}, None, {}

    def gap(room: float) -> float:
        return st.fmean(target_return(signatures[k], tg[k], tout, room) for k in keys) - mean_tr

    lo, hi = tout + 1.5, min(tg[k] for k in keys) - 1.0
    if gap(lo) > 0 or gap(hi) < 0:
        return {}, None, {}
    room = brentq(gap, lo, hi, xtol=1e-4)
    needed = {k: target_return(signatures[k], tg[k], tout, room) for k in keys}
    mid = st.fmean(needed.values())
    raw = {k: v - mid for k, v in needed.items()}
    return ({k: max(-limit, min(limit, v)) for k, v in raw.items()}, room,
            {k: abs(v) > limit for k, v in raw.items()})
