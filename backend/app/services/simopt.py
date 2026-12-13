"""预测、仿真与优化类工具（设计文档第五节）：
predict_complaints、sim_scenario_whatif、sim_hydraulic_thermal、optimize_dispatch。

方法与假设（如实说明）：
  · 投诉预测：用各站机理模型在气象预报下按当前设定推算逐时室温（以当前实测与模型的偏差做持续性校正，
    室温按约 8 小时时间常数滞后），再按楼栋偏差与户位置修正推到每户，计算低于 18℃ 的度时数；
    每户投诉概率 p = 1 − exp(−λ·度时)，λ 默认 0.001/(℃·h) 是**假设值**，没有用真实投诉数据标定，
    结果只适合排序和预警，不适合当作准确的投诉件数。
  · 管网水力热力仿真：单热源星形简化模型——循环泵 H = r²H₀ − aG²（H₀ 取当前压差的 1.25 倍，假设值），
    各支路阻力 S 与站内导纳 c 用当前实测流量和压差标定，阀门等百分比特性；求解总流量使各支路流量之和与泵曲线一致。
    阀门开度在短时内视为不变（控制器尚未重新调节），所以结果反映的是“调整瞬间的水力再分配”。
  · 调度优化：热泵能源站为线性规划（scipy HiGHS），燃气锅炉为台数动态规划（含启停成本假设）；
    热电联产首站转到 optimize_power_heat（services/chp.py），机组热电特性为 chp_units.toml 中的模拟假设值。
"""
from __future__ import annotations

import math

import numpy as np
from scipy import optimize

from ..config import GAS_LHV_MJ, PRICE, SOURCE_BY_ID, STATION_BY_ID, STATIONS
from ..sim.history import HP_CAP, elec_price, load_ratio
from ..sim.physics import build_station_model, interp_curve, valve_fraction
from .diagnose import heat_at_flow
from .weather_svc import weather_report

LAMBDA = 0.001          # 每户每 ℃·h 欠温的投诉强度（假设值：连续 3 天低 1.5℃ 约 10% 的户投诉）
TANK_CAP, EB_CAP, TANK_ETA = 70.0, 10.0, 0.98
BOILER_CAP, BOILER_START_COST = 14.0, 300.0


class SimOptError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _r(v, n=2):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else round(f, n)


class SimOptService:
    def __init__(self, store, engine, ai, ops, master):
        self.store, self.engine, self.ai, self.ops, self.md = store, engine, ai, ops, master
        self.models = {s.id: build_station_model(s) for s in STATIONS}

    # ---------- 稳态（按当前或给定设定） ----------
    def _steady(self, sid: str, tout, ts1_delta: float = 0.0, settings: dict | None = None) -> dict:
        st = STATION_BY_ID[sid]
        m = self.models[sid]
        s = self.engine.st[sid]
        cfg = {"mode": s.mode, "curve": s.curve, "ts2_fixed": s.ts2_fixed, "valve_set": s.valve_set, "freq": s.freq}
        cfg.update(settings or {})
        tout = np.atleast_1d(np.asarray(tout, dtype=float))
        ts1 = interp_curve(tout, SOURCE_BY_ID[st.source_id].curve) - 0.6 * st.dp_drop + ts1_delta
        dpr = m.dp_ratio(load_ratio(tout))
        if cfg["mode"] == "manual":
            v = np.full_like(tout, cfg["valve_set"] / 100)
            sp = None
        else:
            sp = interp_curve(tout, cfg["curve"]) if cfg["mode"] == "curve" else np.full_like(tout, cfg["ts2_fixed"])
            v, _ = m.valve_for_ts2(ts1, tout, sp, dpr, cfg["freq"])
        r = m.solve(ts1, tout, v, dpr, cfg["freq"])
        return {"tin": r["tin"], "ts2": r["ts2"], "heat_mw": r["heat_mw"], "valve": v * 100, "ts1": ts1}

    # ================================================================ 投诉预测
    def predict_complaints(self, scope: str, horizon: int = 24, sources=None, lam: float = LAMBDA) -> dict:
        if horizon not in (24, 48, 72):
            raise SimOptError("BAD_HORIZON", "horizon 须为 24 / 48 / 72 小时")
        sts = [s.id for s in STATIONS if (scope in ("NET", None) and (sources is None or s.source_id in sources))
               or s.id == scope or s.source_id == scope]
        if not sts:
            raise SimOptError("BAD_SCOPE", "范围内没有热力站")
        fc = weather_report(self.store, horizon)["data"]["forecast_hourly"]
        tout = np.array([x["tout"] for x in fc], float)
        snap = self.engine.snapshot["stations"]
        rows, buildings, net_series = [], [], np.zeros(len(tout))
        area_tot = 0.0
        for sid in sts:
            ss = self._steady(sid, tout)["tin"]
            now_ss = float(self._steady(sid, [snap[sid]["tout"]])["tin"][0])
            bias = float(snap[sid]["tin"]) - now_ss if snap[sid]["online"] else 0.0
            # 室温一阶滞后：时间常数约 8 小时
            tin = np.empty_like(ss)
            cur = float(snap[sid]["tin"])
            a = 1 - math.exp(-1 / 8)
            for i, x in enumerate(ss + bias):
                cur = cur + a * (x - cur)
                tin[i] = cur
            area = STATION_BY_ID[sid].area
            net_series += tin * area
            area_tot += area
            custs = [c for c in self.md.customers.values() if c["station_id"] == sid and c["account"]["status"] != "报停"]
            exp_total, cold, by_b = 0.0, 0, {}
            for c in custs:
                delta = self.md.room_temp(c, 0.0)                    # 户相对站典型室温的偏差
                dh = float(np.clip(18 - (tin + delta), 0, None).sum())
                if dh > 0:
                    cold += 1
                p = 1 - math.exp(-lam * dh)
                exp_total += p
                b = by_b.setdefault(c["building_id"], [0.0, 0, 0])
                b[0] += p
                b[1] += 1 if dh > 0 else 0
                b[2] += 1
            hist = sum(1 for w in self.ops.workorders.values() if w["station_id"] == sid and w["type"] == "不热")
            rows.append({"station_id": sid, "name": STATION_BY_ID[sid].name, "tin_now": _r(snap[sid]["tin"]),
                         "tin_min_pred": _r(tin.min()), "hours_below_18": int((tin < 18).sum()),
                         "households": len(custs), "households_cold": cold, "expected_complaints": _r(exp_total, 1),
                         "history_cold_workorders": hist})
            for bid, (pe, ncold, n) in by_b.items():
                if pe >= 0.5:
                    buildings.append({"building_id": bid, "name": self.md.buildings[bid]["name"], "station_id": sid,
                                      "expected_complaints": _r(pe, 1), "households_cold": ncold, "households": n})
        rows.sort(key=lambda r: -(r["expected_complaints"] or 0))
        buildings.sort(key=lambda b: -b["expected_complaints"])
        total = sum(r["expected_complaints"] or 0 for r in rows)
        return {"scope": scope, "horizon_h": horizon, "expected_complaints_total": _r(total, 1),
                "stations": rows, "buildings_at_risk": buildings[:15],
                "series": {"ts": [x["ts"] for x in fc], "tout": [_r(x) for x in tout],
                           "tin_area_weighted": [_r(x) for x in net_series / max(area_tot, 1)]},
                "assumptions": [f"投诉强度 λ = {lam}/(℃·h) 为假设值，未用真实投诉数据标定；结果用于排序和预警",
                                "室温按当前设定的机理模型推算，并用当前实测偏差做持续性校正；未考虑之后的人工调控",
                                "户室温 = 站典型室温 + 楼栋偏差 − 顶层/首层/边户修正（与用户 360 的估算口径一致）"],
                "confidence": 0.4}

    # ================================================================ 情景推演（稳态）
    def whatif(self, *, scope: str, tout: float | None = None, tout_delta: float = 0.0, ts1_delta: dict | None = None,
               stations: dict | None = None, sources=None) -> dict:
        snap = self.engine.snapshot
        t_now = float(snap["tout"])
        t_new = float(tout) if tout is not None else t_now + float(tout_delta or 0)
        if not -40 <= t_new <= 20:
            raise SimOptError("BAD_TOUT", "室外温度须在 −40～20℃ 之间")
        ts1_delta = ts1_delta or {}
        changes = stations or {}
        sts = [s.id for s in STATIONS if (scope in ("NET", None) and (sources is None or s.source_id in sources))
               or s.id == scope or s.source_id == scope]
        for sid, ch in changes.items():
            if sid not in sts:
                raise SimOptError("BAD_STATION", f"{sid} 不在推演范围内")
            bad = set(ch) - {"curve_offset", "ts2_fixed", "valve", "freq", "mode"}
            if bad:
                raise SimOptError("BAD_CHANGE", f"站点参数只支持 curve_offset、ts2_fixed、valve、freq、mode，不支持 {bad}")
        rows, by_src = [], {}
        for sid in sts:
            st = STATION_BY_ID[sid]
            s = self.engine.st[sid]
            base = self._steady(sid, [t_now])
            ch = changes.get(sid, {})
            settings = {}
            if "curve_offset" in ch:
                settings["curve"] = [[x, y + float(ch["curve_offset"])] for x, y in s.curve]
            if "ts2_fixed" in ch:
                settings.update(mode="fixed", ts2_fixed=float(ch["ts2_fixed"]))
            if "valve" in ch:
                settings.update(mode="manual", valve_set=float(ch["valve"]))
            if "freq" in ch:
                settings["freq"] = float(ch["freq"])
            if "mode" in ch:
                settings["mode"] = ch["mode"]
            new = self._steady(sid, [t_new], float(ts1_delta.get(st.source_id, 0.0)), settings)
            row = {"station_id": sid, "name": st.name, "changed": bool(ch)}
            for k in ("tin", "ts2", "heat_mw", "valve"):
                row[k] = {"base": _r(base[k][0]), "scenario": _r(new[k][0]), "delta": _r(new[k][0] - base[k][0])}
            rows.append(row)
            x = by_src.setdefault(st.source_id, [0.0, 0.0])
            x[0] += float(base["heat_mw"][0])
            x[1] += float(new["heat_mw"][0])
        srcs = [{"source_id": k, "name": SOURCE_BY_ID[k].name, "heat_base_mw": _r(a * 1.03), "heat_scenario_mw": _r(b * 1.03),
                 "load_pct_scenario": _r(b * 1.03 / SOURCE_BY_ID[k].capacity_mw * 100, 1),
                 "overload": b * 1.03 > SOURCE_BY_ID[k].capacity_mw * 0.95} for k, (a, b) in by_src.items()]
        cold = [r["name"] for r in rows if r["tin"]["scenario"] is not None and r["tin"]["scenario"] < 18]
        findings = []
        if cold:
            findings.append("推演后稳态室温低于 18℃：" + "、".join(cold))
        for x in srcs:
            if x["overload"]:
                findings.append(f"{x['name']}负荷率 {x['load_pct_scenario']}%，接近或超过容量")
        return {"tout": {"base": _r(t_now), "scenario": _r(t_new)}, "stations": rows, "sources": srcs,
                "findings": findings or ["推演后各站稳态室温不低于 18℃，热源负荷在容量内"],
                "method": "各站机理模型稳态计算（气候补偿/定供温模式下阀门按设定自动调节）；不含管网水力耦合（见 sim_hydraulic_thermal）"}

    # ================================================================ 管网水力热力
    def hydraulic(self, source_id: str, valves: dict | None = None, pump_speed_pct: float = 100.0,
                  ts1_delta: float = 0.0) -> dict:
        if source_id not in SOURCE_BY_ID:
            raise SimOptError("BAD_SCOPE", "须指定热源（一个管网）")
        valves = valves or {}
        if not 50 <= pump_speed_pct <= 110:
            raise SimOptError("BAD_PUMP", "循环泵转速须在额定的 50%–110% 之间")
        snap = self.engine.snapshot
        src = SOURCE_BY_ID[source_id]
        sr = snap["sources"][source_id]
        sts = [s for s in STATIONS if s.source_id == source_id]
        for sid, v in valves.items():
            if sid not in {s.id for s in sts}:
                raise SimOptError("BAD_STATION", f"{sid} 不属于该管网")
            if not 0 <= float(v) <= 100:
                raise SimOptError("BAD_VALVE", "阀门开度须在 0–100%")
        dp_src = float(sr["p_s"] - sr["p_r"])
        br = []
        for st in sts:
            r = snap["stations"][st.id]
            g = max(float(r["g1"]), 1e-3)
            dp = max(float(r["p1s"] - r["p1r"]), 0.02)
            vf = max(float(valve_fraction(r["valve"] / 100)), 1e-3)
            S = max(dp_src - dp, 1e-4) / g ** 2
            c = g / (vf * math.sqrt(dp))
            br.append({"st": st, "g0": g, "dp0": dp, "S": S, "c": c, "v0": float(r["valve"]),
                       "v": float(valves.get(st.id, r["valve"])), "ts1_0": float(r["ts1"]), "tin0": float(r["tin"])})
        G0 = sum(b["g0"] for b in br)
        H0 = dp_src * 1.25
        a = (H0 - dp_src) / G0 ** 2
        rs = pump_speed_pct / 100

        def flows(dpm, use_new=True):
            out = []
            for b in br:
                vf = float(valve_fraction((b["v"] if use_new else b["v0"]) / 100))
                if vf <= 1e-6:
                    out.append(0.0)
                    continue
                out.append(math.sqrt(max(dpm, 0) / (1 / (b["c"] ** 2 * vf ** 2) + b["S"])))
            return out

        def solve(use_new):
            f = lambda G: sum(flows(rs ** 2 * H0 - a * G ** 2 if use_new else H0 - a * G ** 2, use_new)) - G  # noqa: E731
            hi = math.sqrt((rs ** 2 if use_new else 1) * H0 / a)
            G = optimize.brentq(f, 1e-6, hi)
            dpm = (rs ** 2 if use_new else 1) * H0 - a * G ** 2
            return G, dpm, flows(dpm, use_new)

        Gb, _, gb = solve(False)
        calib_err = max(abs(x - b["g0"]) / b["g0"] for x, b in zip(gb, br))
        G, dpm, gs = solve(True)
        tout = float(snap["tout"])
        rows = []
        for b, g in zip(br, gs):
            st = b["st"]
            loss = (float(sr["ts1"]) - b["ts1_0"]) * b["g0"] / max(g, 1e-3)
            ts1 = float(sr["ts1"]) + ts1_delta - max(loss, 0)
            m = self.models[st.id]
            q, tin = heat_at_flow(m, g / 3.6, ts1, tout)
            q0, tin0_model = heat_at_flow(m, b["g0"] / 3.6, b["ts1_0"], tout)
            tin = tin + (b["tin0"] - tin0_model)               # 以当前实测为基准的偏差校正
            dp_new = g ** 2 / (b["c"] ** 2 * max(float(valve_fraction(b["v"] / 100)), 1e-6) ** 2) if g > 0 else 0.0
            rows.append({"station_id": st.id, "name": st.name, "valve": {"base": _r(b["v0"], 1), "scenario": _r(b["v"], 1)},
                         "g1_tph": {"base": _r(b["g0"], 1), "scenario": _r(g, 1), "delta_pct": _r((g / b["g0"] - 1) * 100, 1)},
                         "dp_mpa": {"base": _r(b["dp0"], 3), "scenario": _r(dp_new, 3)},
                         "ts1": {"base": _r(b["ts1_0"], 1), "scenario": _r(ts1, 1)},
                         "heat_mw": {"base": _r(q0 / 1000), "scenario": _r(q / 1000)},
                         "tin_steady": {"base": _r(b["tin0"]), "scenario": _r(tin)}})
        findings = []
        for r in rows:
            if r["valve"]["base"] == r["valve"]["scenario"] and abs(r["g1_tph"]["delta_pct"] or 0) >= 3:
                findings.append(f"{r['name']}未调整，流量因水力耦合变化 {r['g1_tph']['delta_pct']}%")
        return {"source_id": source_id, "source_name": src.name,
                "network": {"flow_tph": {"base": _r(G0, 1), "scenario": _r(G, 1)},
                            "head_mpa": {"base": _r(dp_src, 3), "scenario": _r(dpm, 3)}, "pump_speed_pct": pump_speed_pct},
                "stations": rows, "calibration_error_pct": _r(calib_err * 100, 3),
                "findings": findings or ["各站流量变化均小于 3%"],
                "method": "星形简化管网：泵 H=r²H₀−aG²（H₀=1.25×当前压差，假设）；支路阻力与站内导纳按当前实测标定；"
                          "阀门开度短时不变；外网温降与流量成反比；稳态室温按机理模型并以当前实测校正"}

    # ================================================================ 调度优化
    def optimize_power_heat(self, source_id: str, horizon: int = 24, sources=None) -> dict:
        """热电协同优化（optimize_power_heat）：机组参数、煤耗曲线、电价全部取自 chp_units.toml（假设值）。"""
        from .chp import ChpError, load_config, run
        src = SOURCE_BY_ID.get(source_id)
        if src is None or src.kind != "chp":
            raise SimOptError("NOT_CHP", "热电协同优化只适用于热电联产热源（演示中为 HS01）")
        try:
            cfg = load_config()
        except ChpError as e:
            raise SimOptError(e.code, e.message) from None
        if cfg.get("meta", {}).get("source_id") not in (None, source_id):
            raise SimOptError("NO_UNIT_DATA", f"{src.name} 没有机组热电特性配置（配置文件适用于 {cfg['meta']['source_id']}）")
        fc = self.ai.forecast(source_id, max(24, horizon), sources)["data"]["forecast"]
        demand = np.clip(np.array(fc["p50"][:horizon], float), 0, None)
        try:
            r = run(cfg, demand, fc["ts"][:horizon], src.name)
        except ChpError as e:
            raise SimOptError(e.code, e.message) from None
        return {"source_id": source_id, **r}

    def optimize_dispatch(self, source_id: str, horizon: int = 24, sources=None) -> dict:
        if source_id not in SOURCE_BY_ID:
            raise SimOptError("BAD_SCOPE", "须指定热源")
        src = SOURCE_BY_ID[source_id]
        if src.kind == "chp":
            return self.optimize_power_heat(source_id, horizon, sources)
        fc = self.ai.forecast(source_id, max(24, horizon), sources)["data"]["forecast"]
        demand = np.clip(np.array(fc["p50"][:horizon], float), 0, None)
        tout = np.array(fc["tout"][:horizon], float)
        labels = fc["ts"][:horizon]
        hours = np.array([int(x.split(" ")[1][:2]) for x in labels])
        price = elec_price(hours)
        if src.kind == "heatpump":
            return self._opt_heatpump(src, demand, tout, labels, hours, price)
        return self._opt_boilers(src, demand, labels)

    def _opt_heatpump(self, src, D, tout, labels, hours, price):
        T = len(D)
        ts1 = interp_curve(tout, src.curve)
        cop = 4.3 - 0.03 * (ts1 - 60)
        soc0 = float(self.engine.snapshot["sources"][src.id].get("tank_soc", 40.0)) / 100 * TANK_CAP
        # 变量：[hp, eb, ch, dis] × T，再接 soc_1..soc_T
        n = 4 * T + T
        cost = np.zeros(n)
        cost[0:T] = 1000 * price / cop
        cost[T:2 * T] = 1000 * price / 0.99
        A_eq, b_eq = [], []
        for t in range(T):
            row = np.zeros(n)
            row[t], row[T + t], row[2 * T + t], row[3 * T + t] = 1, 1, -1, 1
            A_eq.append(row)
            b_eq.append(D[t])
            row = np.zeros(n)
            row[4 * T + t] = 1
            if t > 0:
                row[4 * T + t - 1] = -1
            row[2 * T + t] = -TANK_ETA
            row[3 * T + t] = 1 / TANK_ETA
            A_eq.append(row)
            b_eq.append(soc0 if t == 0 else 0.0)
        A_ub = [np.eye(n)[4 * T + T - 1] * -1]                # 期末蓄热不少于期初
        b_ub = [-soc0]
        bounds = [(0, HP_CAP)] * T + [(0, EB_CAP)] * T + [(0, EB_CAP)] * T + [(0, EB_CAP)] * T + [(0, TANK_CAP)] * T
        res = optimize.linprog(cost, A_ub=np.array(A_ub), b_ub=b_ub, A_eq=np.array(A_eq), b_eq=b_eq, bounds=bounds,
                               method="highs")
        # 基准：现行规则（热泵满发，谷电电极锅炉蓄热，平峰放热）
        s, base_cost = soc0, 0.0
        for t in range(T):
            hp = min(D[t], HP_CAP)
            rest = D[t] - hp
            if hours[t] >= 23 or hours[t] < 7:
                eb = min(EB_CAP, rest + (TANK_CAP - s))
                s = min(TANK_CAP, s + (eb - rest))
            else:
                dis = min(rest, s)
                s -= dis
                eb = rest - dis
            base_cost += 1000 * price[t] * (hp / cop[t] + eb / 0.99)
        if not res.success:
            return {"source_id": src.id, "source_name": src.name, "optimized": False,
                    "reason": f"线性规划无可行解：{res.message}（预测负荷可能超过热泵 + 电极锅炉 + 蓄热的能力）"}
        x = res.x
        rows = [{"t": labels[t], "price": _r(price[t], 2), "demand_mw": _r(D[t]), "hp_mw": _r(x[t]), "eb_mw": _r(x[T + t]),
                 "charge_mw": _r(x[2 * T + t]), "discharge_mw": _r(x[3 * T + t]),
                 "soc_pct": _r(x[4 * T + t] / TANK_CAP * 100, 1), "cop": _r(cop[t])} for t in range(T)]
        opt_cost = float(res.fun)
        return {"source_id": src.id, "source_name": src.name, "optimized": True, "horizon_h": T,
                "cost": {"baseline_yuan": _r(base_cost, 0), "optimized_yuan": _r(opt_cost, 0),
                         "saving_yuan": _r(base_cost - opt_cost, 0),
                         "saving_pct": _r((1 - opt_cost / base_cost) * 100, 1) if base_cost else None},
                "schedule": rows,
                "method": "线性规划：最小化用电成本（热泵按 COP、电极锅炉效率 0.99），满足逐时负荷与蓄热罐容量/充放功率约束，"
                          f"期末蓄热不少于期初；负荷取 AI 预测 P50；蓄热罐往返效率 {TANK_ETA}²；基准为现行规则运行"}

    def _opt_boilers(self, src, D, labels):
        T = len(D)
        nmax = sum(1 for u in src.units if u["type"] == "boiler")

        def gas(heat, n):
            part = heat / (n * BOILER_CAP)
            if part > 1.0:
                return None
            eta = 0.93 - 0.06 * abs(part - 0.75)
            return heat * 3600 / (eta * GAS_LHV_MJ)          # Nm³/h

        INF = float("inf")
        best = {n: (gas(D[0], n) * PRICE["gas"] if gas(D[0], n) is not None else INF, [n]) for n in range(1, nmax + 1)}
        for t in range(1, T):
            nb = {}
            for n in range(1, nmax + 1):
                g = gas(D[t], n)
                if g is None:
                    nb[n] = (INF, [])
                    continue
                cands = [(c + g * PRICE["gas"] + max(0, n - m) * BOILER_START_COST, path + [n]) for m, (c, path) in best.items()]
                nb[n] = min(cands, key=lambda x: x[0])
            best = nb
        cost, path = min(best.values(), key=lambda x: x[0])
        if cost == INF:
            return {"source_id": src.id, "source_name": src.name, "optimized": False, "reason": "预测负荷超过锅炉总容量"}
        base_n = [max(1, math.ceil(d / (BOILER_CAP * 0.92))) for d in D]
        base_cost = sum((gas(d, n) or 0) * PRICE["gas"] for d, n in zip(D, base_n)) + \
            sum(max(0, b - a) for a, b in zip(base_n, base_n[1:])) * BOILER_START_COST
        rows = [{"t": labels[t], "demand_mw": _r(D[t]), "boilers_opt": path[t], "boilers_rule": base_n[t],
                 "part_load_pct": _r(D[t] / (path[t] * BOILER_CAP) * 100, 1),
                 "gas_nm3h": _r(gas(D[t], path[t]), 0)} for t in range(T)]
        return {"source_id": src.id, "source_name": src.name, "optimized": True, "horizon_h": T,
                "cost": {"baseline_yuan": _r(base_cost, 0), "optimized_yuan": _r(cost, 0),
                         "saving_yuan": _r(base_cost - cost, 0),
                         "saving_pct": _r((1 - cost / base_cost) * 100, 1) if base_cost else None},
                "schedule": rows,
                "method": "动态规划选择逐时运行台数：锅炉效率 η=0.93−0.06|负荷率−0.75|，单台 14 MW；"
                          f"每次启动计 {BOILER_START_COST:.0f} 元（假设）；负荷取 AI 预测 P50；基准为现行按 92% 负荷率加机规则"}
