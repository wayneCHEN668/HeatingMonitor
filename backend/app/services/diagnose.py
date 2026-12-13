"""分析诊断类工具（设计文档第四节）：
analyze_room_temp_compliance、analyze_compare、analyze_hydraulic_imbalance、analyze_equipment_health、analyze_root_cause。

方法要点（数据分析口径）：
  · 水力失调度 x = 实际一次流量 / 达到 20℃ 室温所需流量。所需流量用该站机理模型（ε-NTU 换热器 + 建筑热平衡）
    在当前室外温度、一次供温下反解；x < 0.85 欠流，> 1.15 过流（行业常用 ±15% 作为可接受范围）。
    同时检验失调度与“距热源距离”的秩相关（Spearman），用来判断是否“近热远冷”。
  · 换热器性能：UA_obs = Q₂ / LMTD（逆流对数平均温差），用 Theil–Sen 稳健斜率估计趋势；
    一/二次侧热量偏差同时偏大时，优先判为测温或计量异常，而不是结垢。
  · 对比分析的两期比较用 Welch t 检验给出 p 值；逐日数据有自相关，p 值偏乐观，只作参考。
  · 根因分析逐条检验候选原因并给出证据与得分，只排序、不下结论，须现场确认。
"""
from __future__ import annotations

import math
from datetime import timedelta

import numpy as np
from scipy import optimize, stats

from ..config import CP, SOURCE_BY_ID, STATION_BY_ID, STATIONS, T_ROOM_TARGET
from ..sim.history import now_local
from ..sim.physics import build_station_model, eps_counterflow, interp_curve
from .analytics import hdd, name_of

X_LOW, X_HIGH = 0.85, 1.15


class DiagnoseError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _r(v, n=2):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else round(f, n)


def heat_at_flow(model, g1_kgps, ts1, tout, freq=None) -> tuple[float, float]:
    """给定一次流量（kg/s），求稳态热量（kW）与室温。"""
    c1 = max(g1_kgps * CP, 1e-6)
    c2 = float(model.c2(freq))
    eps, cmin = eps_counterflow(model.ua, c1, c2)
    E = max(float(eps * cmin), 1e-6)
    k1, k2 = model.k1, model.k2
    q = max(k1 * (ts1 - tout) / (1 + k1 / E - k1 / (2 * c2) + k1 / k2), 0.0)
    return q, tout + q / k2


def required_flow(model, ts1, tout, target=T_ROOM_TARGET, freq=None) -> float | None:
    """达到目标室温所需的一次流量（kg/s）；一次供温不足、加大流量也达不到时返回 None。"""
    q_req = model.k2 * (target - tout)
    if q_req <= 0:
        return 0.0
    f = lambda g: heat_at_flow(model, g, ts1, tout, freq)[0] - q_req  # noqa: E731
    hi = model.g1_max * 20
    if f(hi) < 0:
        return None
    return float(optimize.brentq(f, 1e-4, hi, xtol=1e-4))


class DiagnoseService:
    def __init__(self, store, engine, control, ops, kb, master):
        self.store, self.engine, self.control, self.ops, self.kb, self.md = store, engine, control, ops, kb, master
        self.models = {s.id: build_station_model(s) for s in STATIONS}

    def _window(self, sid: str, hours: int):
        df = self.store.stations[sid]
        return df.loc[df.index >= df.index.max() - timedelta(hours=hours - 1)]

    def _stations(self, scope: str, sources) -> list[str]:
        if scope in STATION_BY_ID:
            return [scope]
        if scope in SOURCE_BY_ID:
            return [s.id for s in STATIONS if s.source_id == scope]
        return [s.id for s in STATIONS if sources is None or s.source_id in sources]

    # ================================================================ 室温达标
    def room_temp_compliance(self, scope: str, days: int, sources=None) -> dict:
        end = now_local()
        start = end - timedelta(days=days)
        rows, daily = [], {}
        for sid in self._stations(scope, sources):
            t = self.store.stations[sid]["tin"]
            t = t[(t.index >= start) & (t.index < end)].dropna()
            if t.empty:
                continue
            st = STATION_BY_ID[sid]
            hh = sum(b["households"] for b in self.md.buildings.values() if b["station_id"] == sid)
            comp = float((t >= 18).mean())
            rows.append({"station_id": sid, "name": st.name, "compliance": _r(comp * 100, 1),
                         "under_h": int((t < 18).sum()), "severe_under_h": int((t < 16).sum()),
                         "over_h": int((t > 23.5).sum()), "mean": _r(t.mean()), "min": _r(t.min()),
                         "households": hh, "households_affected_est": int(round(hh * (1 - comp)))})
            for d, g in t.groupby(t.index.date):
                x = daily.setdefault(d, [0, 0])
                x[0] += int((g >= 18).sum())
                x[1] += len(g)
        if not rows:
            raise DiagnoseError("NO_DATA", "期间内无室温数据")
        trend = [{"date": d.strftime("%m-%d"), "compliance": _r(a / b * 100, 1)} for d, (a, b) in sorted(daily.items())]
        tot_h = sum(r["under_h"] + 0 for r in rows)
        overall = sum(r["compliance"] * 1 for r in rows) / len(rows)
        findings = []
        worst = sorted(rows, key=lambda r: r["compliance"])[:3]
        for r in worst:
            if r["compliance"] < 99:
                findings.append(f"{r['name']}达标率 {r['compliance']}%，欠热 {r['under_h']} 小时")
        over = [r for r in rows if r["over_h"] > days * 24 * 0.2]
        if over:
            findings.append("过量供热（室温 >23.5℃ 超过 20% 时间）：" + "、".join(r["name"] for r in over))
        if len(trend) >= 4:
            slope = stats.theilslopes([x["compliance"] for x in trend])[0]
            if abs(slope) >= 0.5:
                findings.append(f"达标率逐日{'上升' if slope > 0 else '下降'}，约 {abs(slope):.1f} 个百分点/天")
        return {"scope": scope, "scope_name": name_of(scope, sources), "days": days,
                "overall_compliance": _r(overall, 1), "under_hours_total": tot_h,
                "stations": sorted(rows, key=lambda r: r["compliance"]), "daily": trend,
                "findings": findings or ["各站室温达标良好"],
                "method": "达标：典型室温 ≥18℃（POL-02 §1）；过量供热：>23.5℃；受影响户数 = 户数 ×（1 − 达标率），为估算"}

    # ================================================================ 对比
    def compare(self, objects: list[str], metrics: list[str], start, end, base_start=None, base_end=None,
                sources=None) -> dict:
        allowed = {"norm_heat": ("修正单耗", "kJ/(m²·℃·d)"), "tin": ("平均室温", "℃"), "unit_water": ("单位面积补水", "kg/(m²·d)"),
                   "unit_elec": ("单位面积电耗", "Wh/(m²·d)"), "compliance": ("室温达标率", "%"), "heat_gj": ("供热量", "GJ")}
        bad = [m for m in metrics if m not in allowed]
        if bad or not metrics:
            raise DiagnoseError("BAD_METRIC", f"metrics 可选：{'、'.join(allowed)}")
        if not objects or len(objects) > 13:
            raise DiagnoseError("BAD_ARGS", "objects 为 1–13 个热力站或热源")

        def daily_metrics(oid, a, b):
            df = self.store.frame(oid, sources)
            df = df.loc[(df.index >= a) & (df.index < b)]
            from .analytics import area_of
            area = area_of(oid, sources)
            out = {}
            for d, g in df.groupby(df.index.date):
                if len(g) < 20:
                    continue
                h = hdd(g["tout"])
                days = len(g) / 24
                out[d] = {"norm_heat": g["heat_gj"].sum() * 1e6 / (area * h) if h > 0.5 else np.nan,
                          "tin": g["tin"].mean() if "tin" in g else np.nan,
                          "unit_water": g["water_t"].sum() * 1000 / area / days,
                          "unit_elec": g["elec_kwh"].sum() * 1000 / area / days,
                          "compliance": (g["tin"] >= 18).mean() * 100 if "tin" in g else np.nan,
                          "heat_gj": g["heat_gj"].sum()}
            return out

        result = []
        if base_start is not None:                     # 同一对象两期对比
            for oid in objects:
                cur, base = daily_metrics(oid, start, end), daily_metrics(oid, base_start, base_end)
                for m in metrics:
                    a = np.array([v[m] for v in cur.values() if not np.isnan(v[m])])
                    b = np.array([v[m] for v in base.values() if not np.isnan(v[m])])
                    if len(a) < 2 or len(b) < 2:
                        continue
                    t = stats.ttest_ind(a, b, equal_var=False)
                    result.append({"object_id": oid, "object_name": name_of(oid, sources), "metric": m,
                                   "label": allowed[m][0], "unit": allowed[m][1], "current": _r(a.mean()),
                                   "base": _r(b.mean()), "diff": _r(a.mean() - b.mean()),
                                   "diff_pct": _r((a.mean() / b.mean() - 1) * 100, 1) if b.mean() else None,
                                   "p_value": _r(t.pvalue, 4), "n_days": [len(a), len(b)],
                                   "significant": bool(t.pvalue < 0.05)})
            mode = "periods"
        else:                                          # 多对象同期对比
            per = {oid: daily_metrics(oid, start, end) for oid in objects}
            for m in metrics:
                vals = {oid: np.nanmean([v[m] for v in d.values()]) if d else np.nan for oid, d in per.items()}
                ok = [v for v in vals.values() if not np.isnan(v)]
                mean = float(np.mean(ok)) if ok else np.nan
                ranked = sorted([o for o in vals if not np.isnan(vals[o])], key=lambda o: -vals[o])
                for oid in objects:
                    v = vals[oid]
                    result.append({"object_id": oid, "object_name": name_of(oid, sources), "metric": m,
                                   "label": allowed[m][0], "unit": allowed[m][1], "value": _r(v),
                                   "vs_mean_pct": _r((v / mean - 1) * 100, 1) if mean and not np.isnan(v) else None,
                                   "rank": ranked.index(oid) + 1 if oid in ranked else None, "of": len(ranked)})
            mode = "objects"
        return {"mode": mode, "rows": result, "start": start.isoformat(timespec="minutes"), "end": end.isoformat(timespec="minutes"),
                "base": [base_start.isoformat(timespec="minutes"), base_end.isoformat(timespec="minutes")] if base_start else None,
                "method": "逐日计算指标后取均值；单耗做度日数修正；两期对比用 Welch t 检验（逐日数据有自相关，p 值偏乐观）"}

    # ================================================================ 水力失调
    def hydraulic_imbalance(self, source_id: str, hours: int = 24, sources=None) -> dict:
        if source_id not in SOURCE_BY_ID:
            raise DiagnoseError("BAD_SCOPE", "须指定热源（一个管网）")
        src = SOURCE_BY_ID[source_id]
        rows = []
        for st in [s for s in STATIONS if s.source_id == source_id]:
            w = self._window(st.id, hours)
            m = self.models[st.id]
            ts1, tout, g1 = float(w["ts1"].mean()), float(w["tout"].mean()), float(w["g1"].mean())
            req = required_flow(m, ts1, tout)
            x = g1 / (req * 3.6) if req else None
            dp = float((w["p1s"] - w["p1r"]).mean())
            valve = float(w["valve"].mean())
            sat_h = int(w["valve_sat"].sum()) if "valve_sat" in w else 0
            dist = math.dist(st.xy, src.xy) * 0.02
            if req is None:
                state, advice = "供温不足", "一次供温过低，加大流量也达不到 20℃，需提高热源出口温度或检查外网温降"
            elif x < X_LOW:
                if valve > 95 or sat_h:
                    state, advice = "欠流", "调节阀已接近全开仍欠流：资用压差不足（远端失调），宜调整上游站平衡阀或提高主循环泵扬程"
                else:
                    state, advice = "欠流", "调节阀未开足：检查控制曲线/设定是否偏低，或阀门执行器故障"
            elif x > X_HIGH:
                state, advice = "过流", "流量超过需要：近端过流抢水，宜关小平衡阀或下调曲线，可节热并改善远端"
            else:
                state, advice = "正常", ""
            rows.append({"station_id": st.id, "name": st.name, "distance_km": _r(dist, 2), "g1_tph": _r(g1, 1),
                         "g1_required_tph": _r(req * 3.6, 1) if req else None, "x": _r(x, 2), "state": state,
                         "dp_mpa": _r(dp, 3), "valve_pct": _r(valve, 1), "valve_saturated_h": sat_h,
                         "tin": _r(w["tin"].mean()), "advice": advice})
        xs = [r["x"] for r in rows if r["x"] is not None]
        rho = p = None
        if len(xs) >= 4:
            res = stats.spearmanr([r["distance_km"] for r in rows if r["x"] is not None], xs)
            rho, p = _r(res.statistic, 2), _r(res.pvalue, 3)
        findings = []
        under = [r for r in rows if r["state"] in ("欠流", "供温不足")]
        over = [r for r in rows if r["state"] == "过流"]
        if under:
            findings.append("欠流：" + "、".join(f"{r['name']}（x={r['x']}）" for r in under))
        if over:
            findings.append("过流：" + "、".join(f"{r['name']}（x={r['x']}）" for r in over))
        if rho is not None and rho <= -0.5:
            findings.append(f"失调度随距离增加而下降（Spearman ρ={rho}，p={p}），呈“近热远冷”")
        return {"source_id": source_id, "source_name": src.name, "hours": hours, "stations": rows,
                "network": {"x_min": _r(min(xs), 2) if xs else None, "x_max": _r(max(xs), 2) if xs else None,
                            "spread": _r(max(xs) / min(xs), 2) if xs and min(xs) > 0 else None,
                            "std": _r(float(np.std(xs)), 3) if xs else None, "spearman_rho_distance": rho, "p_value": p},
                "findings": findings or ["各站水力失调度均在 0.85–1.15 之间"],
                "method": f"x = 近 {hours} 小时平均一次流量 / 机理模型反解的达到 20℃ 所需流量；"
                          f"欠流 x<{X_LOW}，过流 x>{X_HIGH}；距离为拓扑示意直线距离"}

    # ================================================================ 设备健康
    def equipment_health(self, scope: str, days: int = 14, sources=None) -> dict:
        out = []
        for sid in self._stations(scope, sources):
            st = STATION_BY_ID[sid]
            m = self.models[sid]
            w = self._window(sid, days * 24)
            issues, score = [], 100.0
            # 换热器：UA 观测值趋势
            a, b = (w["ts1"] - w["ts2"]).to_numpy(), (w["tr1"] - w["tr2"]).to_numpy()
            ok = (a > 0.5) & (b > 0.5) & (np.abs(a - b) > 1e-3)
            lmtd = np.where(ok, (a - b) / np.log(np.where(ok, a / np.where(ok, b, 1), 2)), np.nan)
            ua = w["q2_mw"].to_numpy() * 1000 / lmtd
            ua = ua[np.isfinite(ua)]
            ua_ratio = ua_trend = None
            if len(ua) >= 48:
                ua_ratio = float(np.median(ua) / m.ua)
                sl = stats.theilslopes(ua, np.arange(len(ua)) / 24.0)[0]
                ua_trend = float(sl * 30 / np.median(ua) * 100)          # %/30天
            # 一/二次侧热量平衡：全期与最近 48 小时取较大者（测温漂移常是近期突发，全期中位数会掩盖它）
            dev = (w["q1_mw"] - w["q2_mw"]).abs() / w["q2_mw"].clip(lower=0.05)
            hb = float(max(dev.median(), dev.iloc[-48:].median()))
            # 阀门
            sat_h = int(w["valve_sat"].sum())
            hunting = float(w["valve"].diff().abs().median())
            # 循环泵：电耗相对相似定律期望
            exp_kw = st.pump_kw * (w["pump_freq"] / 50) ** 3 * 0.85 + 3.0
            pump_ratio = float((w["elec_kwh"] / exp_kw).median())
            # 补水
            mk = float(max(w["water_t"].median(), w["water_t"].iloc[-48:].median())) / max(st.makeup_base, 1e-3)
            if hb > 0.08:
                issues.append({"part": "测温/计量", "severity": 2 if hb > 0.15 else 3,
                               "text": f"一/二次侧热量偏差中位数 {hb * 100:.0f}%，疑似回水测温漂移或热量表误差（MAN-01 §6）"})
                score -= 25 if hb > 0.15 else 12
            if ua_trend is not None and hb <= 0.08:
                if ua_trend < -10:
                    issues.append({"part": "换热器", "severity": 2, "text": f"传热系数下降 {abs(ua_trend):.0f}%/30 天，疑似结垢"})
                    score -= 20
                elif ua_ratio is not None and ua_ratio < 0.7:
                    issues.append({"part": "换热器", "severity": 3, "text": f"传热能力为设计值的 {ua_ratio * 100:.0f}%"})
                    score -= 10
            if sat_h > days * 24 * 0.05:
                issues.append({"part": "调节阀", "severity": 2, "text": f"阀门饱和 {sat_h} 小时（全开仍达不到设定），资用压差不足或阀门卡涩"})
                score -= 15
            if hunting > 5:
                issues.append({"part": "调节阀", "severity": 3, "text": f"逐时开度变化中位数 {hunting:.1f}%，可能振荡，检查 PID 参数"})
                score -= 8
            if pump_ratio > 1.2:
                issues.append({"part": "循环泵", "severity": 3, "text": f"电耗为相似定律期望的 {pump_ratio:.2f} 倍，效率下降或管路阻力增大"})
                score -= 10
            if mk > 3:
                issues.append({"part": "二网/补水", "severity": 1, "text": f"补水量为正常值的 {mk:.1f} 倍，疑似管网泄漏（MAN-01 §2）"})
                score -= 30
            out.append({"station_id": sid, "name": st.name, "score": max(0, round(score)),
                        "grade": "良好" if score >= 85 else "关注" if score >= 65 else "异常",
                        "metrics": {"hx_ua_ratio": _r(ua_ratio, 2), "hx_ua_trend_pct_30d": _r(ua_trend, 1),
                                    "heat_balance_dev": _r(hb * 100, 1), "valve_saturated_h": sat_h,
                                    "valve_step_median": _r(hunting, 2), "pump_power_ratio": _r(pump_ratio, 2),
                                    "makeup_ratio": _r(mk, 2)},
                        "issues": issues})
        out.sort(key=lambda r: r["score"])
        return {"scope": scope, "days": days, "stations": out,
                "method": "换热器 UA = Q₂/LMTD（逆流），Theil–Sen 斜率估计趋势；热量平衡偏差大时 UA 不可信，优先判为测温/计量问题；"
                          "泵按相似定律 P∝f³ 比较；补水与该站正常补水量比较"}

    # ================================================================ 根因
    def root_cause(self, sid: str, symptom: str = "auto", sources=None) -> dict:
        if sid not in STATION_BY_ID:
            raise DiagnoseError("BAD_SCOPE", "根因分析针对单个热力站")
        st = STATION_BY_ID[sid]
        snap = self.engine.snapshot["stations"][sid]
        w = self._window(sid, 24)
        tin = float(snap["tin"])
        if symptom == "auto":
            symptom = "tin_low" if tin < 18.5 else "tin_high" if tin > 22.5 else \
                "makeup_high" if snap["makeup_tph"] > 3 * st.makeup_base else \
                "heat_imbalance" if snap["q2_mw"] > 0.3 and abs(snap["q1_mw"] - snap["q2_mw"]) / snap["q2_mw"] > 0.12 else "none"
        if symptom not in ("tin_low", "tin_high", "makeup_high", "heat_imbalance", "none"):
            raise DiagnoseError("BAD_SYMPTOM", "symptom 须为 auto / tin_low / tin_high / makeup_high / heat_imbalance")
        m = self.models[sid]
        src = SOURCE_BY_ID[st.source_id]
        H = []

        def add(name, score, evidence, check):
            H.append({"cause": name, "score": round(float(min(max(score, 0), 1)), 2), "evidence": evidence, "check": check})

        if not snap["online"]:
            add("通讯中断/数据不可信", 0.9, ["站点当前离线"], "先恢复通讯，再判断工况（MAN-01 §9）")
        tout_now, tout_24 = float(snap["tout"]), float(w["tout"].iloc[0]) if len(w) else float(snap["tout"])
        cmds = [c for c in self.control.list_commands(sid) if c["executed_at"] >= (now_local() - timedelta(hours=24)).isoformat()]
        hyd = next((r for r in self.hydraulic_imbalance(st.source_id, 24)["stations"] if r["station_id"] == sid), None)
        if symptom == "tin_low":
            ts1_exp = float(interp_curve(tout_now, src.curve))
            if snap["ts1"] < ts1_exp - 5:
                add("一次供温不足", 0.6 + min((ts1_exp - snap["ts1"]) / 20, 0.35),
                    [f"一次供温 {snap['ts1']:.1f}℃，热源曲线应为约 {ts1_exp:.1f}℃"], "检查热源出口温度与外网温降")
            if hyd and hyd["state"] in ("欠流", "供温不足"):
                sc = 0.5 + (0.3 if hyd["valve_pct"] > 95 else 0) + min((X_LOW - (hyd["x"] or X_LOW)), 0.2)
                add("资用压差不足/水力失调", sc, [f"失调度 x={hyd['x']}", f"阀门平均开度 {hyd['valve_pct']}%",
                                          f"站内资用压差 {hyd['dp_mpa']} MPa"], hyd["advice"])
            need = float(m.ideal_ts2(tout_now))
            if snap["ts2_set"] is not None and snap["ts2_set"] < need - 2 and abs(snap["ts2"] - snap["ts2_set"]) < 2:
                add("供温设定/气候补偿曲线偏低", 0.55 + min((need - snap["ts2_set"]) / 15, 0.35),
                    [f"二次供温跟踪设定良好（{snap['ts2']:.1f}/{snap['ts2_set']:.1f}℃）",
                     f"按设计参数达到 20℃ 约需 {need:.1f}℃"], "用 optimize_station_curve 重新整定曲线")
            if snap["ts2"] < (snap["ts2_set"] or snap["ts2"]) - 3 and snap["valve"] < 90:
                add("调节阀/控制回路故障", 0.5, [f"供温低于设定 {snap['ts2_set'] - snap['ts2']:.1f}℃ 但阀门只开 {snap['valve']:.0f}%"],
                    "检查执行器、阀位反馈与 PID")
            dt2 = snap["ts2"] - snap["tr2"]
            design_dt = m.ts2_design - m.tr2_design
            if dt2 > design_dt * 1.3:
                add("二次侧循环流量不足", 0.4, [f"二次供回水温差 {dt2:.1f}℃，设计约 {design_dt:.0f}℃"],
                    "检查循环泵频率、过滤器压降、楼栋入口阀（MAN-01 §5）")
            if tout_24 - tout_now > 5:
                add("室外气温骤降（室温滞后）", 0.35 + min((tout_24 - tout_now) / 20, 0.3),
                    [f"24 小时内室外温度由 {tout_24:.1f}℃ 降到 {tout_now:.1f}℃"], "可提前预升温；室温恢复需数小时")
            low_cmd = [c for c in cmds if c["param"] in ("climate_curve", "supply_temp_setpoint", "valve_opening")]
            if low_cmd:
                add("近期调控影响", 0.45, [f"24 小时内调控 {len(low_cmd)} 次：" + "；".join(c["description"] for c in low_cmd[:2])],
                    "用 analyze_control_effect / control_monitor_effect 检查效果，必要时回滚")
            cold = [w2 for w2 in self.ops.workorders.values() if w2["station_id"] == sid and w2["type"] == "不热"
                    and w2["created_at"] >= (now_local() - timedelta(hours=24)).isoformat()]
            if tin >= 18.5 and cold:
                add("楼栋/户内问题（站内参数正常）", 0.5, [f"站典型室温 {tin:.1f}℃ 正常，但 24 小时内有 {len(cold)} 张不热工单"],
                    "按楼栋排查入口阀、户内阀门与散热器排气")
        elif symptom == "tin_high":
            need = float(m.ideal_ts2(tout_now))
            if snap["ts2_set"] and snap["ts2_set"] > need + 2:
                add("曲线/设定偏高", 0.6 + min((snap["ts2_set"] - need) / 15, 0.35),
                    [f"二次供温设定 {snap['ts2_set']:.1f}℃，达到 20℃ 只需约 {need:.1f}℃"], "下调曲线（节能）")
            if hyd and hyd["state"] == "过流":
                add("近端过流", 0.5, [f"失调度 x={hyd['x']}"], hyd["advice"])
            if tout_now - tout_24 > 5:
                add("室外气温回升（调节滞后）", 0.4, [f"24 小时内室外温度升高 {tout_now - tout_24:.1f}℃"], "确认曲线已跟随")
        elif symptom == "makeup_high":
            mk = snap["makeup_tph"] / max(st.makeup_base, 1e-3)
            add("二网泄漏", 0.6 + min(mk / 30, 0.35), [f"补水量 {snap['makeup_tph']:.2f} t/h，为正常值的 {mk:.1f} 倍"],
                "巡查管沟与井室，核对补水泵启停（MAN-01 §2）")
            if snap["p2r"] < 0.22:
                add("定压/补水系统故障", 0.35, [f"二次回水压力 {snap['p2r']:.3f} MPa 偏低"], "检查定压装置与补水泵")
            add("补水计量异常", 0.15, ["补水量与回水压力需对照判断"], "核对水表读数")
        elif symptom == "heat_imbalance":
            dev = abs(snap["q1_mw"] - snap["q2_mw"]) / max(snap["q2_mw"], 0.05)
            add("一次回水测温漂移", 0.55 + min(dev, 0.35), [f"一/二次侧热量偏差 {dev * 100:.0f}%"],
                "便携式测温仪比对一次回水温度（MAN-01 §6）")
            add("热量表计量误差", 0.35, ["二次侧热量与一次侧不一致"], "校验热量表")
        H.sort(key=lambda h: -h["score"])
        desc = {"tin_low": "室温偏低", "tin_high": "室温偏高", "makeup_high": "补水量异常", "heat_imbalance": "一/二次侧热量偏差",
                "none": "未发现明显异常"}[symptom]
        cases = self.kb.similar_cases(f"{st.name} {desc}", object_type="station", top_k=3)["cases"] if symptom != "none" else []
        return {"station_id": sid, "station_name": st.name, "symptom": symptom, "symptom_text": desc,
                "current": {k: _r(snap.get(k)) for k in ("tin", "tout", "ts1", "ts2", "ts2_set", "tr2", "valve", "makeup_tph",
                                                         "q1_mw", "q2_mw")},
                "hypotheses": H, "similar_cases": [{k: c[k] for k in ("case_id", "title", "cause")} for c in cases],
                "note": "按证据强弱排序的候选原因，不是结论；请按“检查”一栏现场确认",
                "method": "逐条检验候选原因：一次供温对比热源曲线、水力失调度、设定与机理模型所需供温、二次侧温差、气温变化、"
                          "近期调控、工单分布；得分为启发式证据强度（0–1）"}
