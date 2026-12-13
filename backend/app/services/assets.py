"""数据查询类工具（设计文档第三节）：data_get_topology、data_get_asset、data_query_metrics、data_get_room_temp_stats。

拓扑坐标为示意坐标（1 单位 ≈ 20 m），管长按直线距离估算；真实项目应来自 GIS 管网数据。
"""
from __future__ import annotations

import math
from datetime import timedelta

import numpy as np
import pandas as pd

from ..config import METRICS, SOURCE_BY_ID, SOURCES, STATION_BY_ID, STATIONS
from ..sim.history import now_local
from .analytics import name_of

KM_PER_UNIT = 0.02
ADDITIVE = {"heat_gj", "elec_kwh", "water_t", "gas_nm3", "steam_t", "cost_yuan"}
EXTRA_METRICS = {"p_s": ("出口供水压力", "MPa"), "p_r": ("回水压力", "MPa"), "g": ("循环流量", "t/h"),
                 "gas_nm3": ("燃气量", "Nm³"), "steam_t": ("抽汽量", "t"), "cost_yuan": ("运行成本", "元"),
                 "tank_soc": ("蓄热率", "%"), "q1_mw": ("一次热功率", "MW"), "q2_mw": ("二次热功率", "MW")}


class AssetError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def metric_text(m: str) -> tuple[str, str]:
    return METRICS.get(m) or EXTRA_METRICS.get(m) or (m, "")


class AssetService:
    def __init__(self, store, engine, master, db=None, ingest=None, breaker=None):
        self.store, self.engine, self.md, self.db, self.ingest, self.breaker = store, engine, master, db, ingest, breaker

    # ---------- 拓扑 ----------
    def topology(self, sources) -> dict:
        srcs = [s for s in SOURCES if sources is None or s.id in sources]
        sts = [s for s in STATIONS if s.source_id in {x.id for x in srcs}]
        bld = {}
        for b in self.md.buildings.values():
            x = bld.setdefault(b["station_id"], {"buildings": 0, "households": 0})
            x["buildings"] += 1
            x["households"] += b["households"]
        edges = []
        for st in sts:
            src = SOURCE_BY_ID[st.source_id]
            dx, dy = st.xy[0] - src.xy[0], st.xy[1] - src.xy[1]
            edges.append({"from": src.id, "to": st.id, "kind": "一级管网（供回水）",
                          "length_km_est": round((abs(dx) + abs(dy)) * KM_PER_UNIT, 2)})     # 示意图按 L 形走线
        return {
            "sources": [{"id": s.id, "name": s.name, "kind": s.kind, "capacity_mw": s.capacity_mw, "xy": s.xy,
                         "stations": [x.id for x in sts if x.source_id == s.id]} for s in srcs],
            "stations": [{"id": s.id, "name": s.name, "source_id": s.source_id, "area_wm2": round(s.area / 1e4, 1),
                          "system": s.system, "autonomy": s.autonomy, "xy": s.xy, **bld.get(s.id, {})} for s in sts],
            "edges": edges,
            "note": "坐标为拓扑示意坐标，管长按 L 形走线直线距离估算（1 单位约 20 m）；水力计算见 sim_hydraulic_thermal",
        }

    # ---------- 资产 ----------
    def asset(self, oid: str) -> dict:
        from ..sim.physics import build_station_model, valve_fraction
        if oid in STATION_BY_ID:
            st = STATION_BY_ID[oid]
            m = build_station_model(st)
            blds = [b for b in self.md.buildings.values() if b["station_id"] == oid]
            equip = self._equipment(oid)
            pts = [p for p in (self.ingest.points.values() if self.ingest else []) if p["object_id"] == oid]
            return {"object_id": oid, "type": "station", "name": st.name, "address": st.address,
                    "source": {"id": st.source_id, "name": SOURCE_BY_ID[st.source_id].name},
                    "area_m2": st.area, "system": "散热器" if st.system == "radiator" else "地暖",
                    "design": {"heat_index_w_m2": st.design_index, "design_load_kw": round(m.q_design),
                               "ts2_tr2": [m.ts2_design, m.tr2_design], "hx_ua_kw_k": round(m.ua, 1),
                               "g1_design_tph": round(m.g1_max * float(valve_fraction(0.75)) * 3.6, 1),
                               "pump_kw": st.pump_kw, "pump_freq_hz": st.pump_freq},
                    "autonomy": {"configured": st.autonomy,
                                 "effective": self.breaker.effective_autonomy(oid) if self.breaker else st.autonomy},
                    "buildings": len(blds), "households": sum(b["households"] for b in blds),
                    "equipment": equip, "points": {"total": len(pts), "writable": sum(1 for p in pts if p["rw"] == "rw"),
                                                   "gateway": pts[0]["gateway_id"] if pts else None}}
        if oid in SOURCE_BY_ID:
            s = SOURCE_BY_ID[oid]
            return {"object_id": oid, "type": "source", "name": s.name, "kind": s.kind, "capacity_mw": s.capacity_mw,
                    "supply_curve": [{"tout": a, "ts1": b} for a, b in s.curve], "p_supply": s.p_supply,
                    "p_return": s.p_return, "pump_kw": s.pump_kw, "equipment": self._equipment(oid),
                    "stations": [{"id": x.id, "name": x.name, "area_wm2": round(x.area / 1e4, 1)} for x in STATIONS
                                 if x.source_id == oid]}
        raise AssetError("NOT_FOUND", f"对象 {oid} 不存在")

    def _equipment(self, oid: str) -> list[dict]:
        if self.db is None:
            return []
        from ..db import asset_equipment
        rows = self.db.rows(asset_equipment.select().where(asset_equipment.c.object_id == oid))
        return [{"equip_id": r["equip_id"], "type": r["type"], "name": r["name"], "cap_mw": r["cap_mw"]} for r in rows]

    # ---------- 通用指标查询 ----------
    def query(self, objects: list[str], metrics: list[str], start, end, grain: str = "day", agg: str | None = None,
              sources=None) -> dict:
        if grain not in ("hour", "day", "week"):
            raise AssetError("BAD_GRAIN", "grain 须为 hour / day / week")
        if agg not in (None, "", "avg", "sum", "min", "max"):
            raise AssetError("BAD_AGG", "agg 须为 avg / sum / min / max")
        if not objects or not metrics or len(objects) > 20 or len(metrics) > 8:
            raise AssetError("BAD_ARGS", "objects 1–20 个、metrics 1–8 个")
        if (end - start) > timedelta(days=400):
            raise AssetError("BAD_RANGE", "查询区间不超过 400 天")
        rule = {"hour": "h", "day": "D", "week": "W-MON"}[grain]
        series, rows = [], []
        idx = None
        for oid in objects:
            df = self.store.frame(oid, sources)
            df = df.loc[(df.index >= start) & (df.index < end)]
            for m in metrics:
                if m not in df.columns:
                    raise AssetError("BAD_METRIC", f"{name_of(oid, sources)} 没有指标 {m}；可用：{'、'.join(c for c in df.columns if c not in ('season', 'valve_sat', 'tr1_true', 'curve_offset'))}")
                a = agg or ("sum" if m in ADDITIVE else "avg")
                rs = df[m].astype(float).resample(rule)
                s = {"avg": rs.mean, "sum": rs.sum, "min": rs.min, "max": rs.max}[a]()
                if grain != "hour":
                    s = s[rs.count() > 0]
                idx = s.index if idx is None else idx.union(s.index)
                series.append((oid, m, a, s))
        idx = idx if idx is not None else pd.DatetimeIndex([])
        fmt = "%m-%d %H:%M" if grain == "hour" else "%Y-%m-%d"
        out_series = []
        for oid, m, a, s in series:
            s = s.reindex(idx)
            lbl, unit = metric_text(m)
            out_series.append({"object_id": oid, "object_name": name_of(oid, sources), "metric": m, "label": lbl,
                               "unit": unit, "agg": a, "values": [None if pd.isna(v) else round(float(v), 3) for v in s],
                               "stats": {"mean": _r(s.mean()), "min": _r(s.min()), "max": _r(s.max()),
                                         "total": _r(s.sum()) if a == "sum" else None}})
        for i, t in enumerate(idx):
            rows.append({"t": t.strftime(fmt), **{f"{x['object_id']}.{x['metric']}": x["values"][i] for x in out_series}})
        return {"grain": grain, "x": [t.strftime(fmt) for t in idx], "series": out_series, "rows": rows[:2000],
                "start": start.isoformat(timespec="minutes"), "end": end.isoformat(timespec="minutes")}

    # ---------- 室温统计 ----------
    def room_temp_stats(self, scope: str, days: int, sources=None) -> dict:
        end = now_local()
        start = end - timedelta(days=days)
        sts = [s for s in STATIONS if (scope in ("NET", None) and (sources is None or s.source_id in sources))
               or s.id == scope or s.source_id == scope]
        rows = []
        for st in sts:
            t = self.store.stations[st.id]["tin"]
            t = t[(t.index >= start) & (t.index < end)].dropna()
            if t.empty:
                continue
            rows.append({"station_id": st.id, "name": st.name, "hours": int(len(t)), "mean": _r(t.mean()),
                         "p10": _r(t.quantile(0.1)), "p50": _r(t.median()), "p90": _r(t.quantile(0.9)),
                         "min": _r(t.min()), "max": _r(t.max()), "below18_h": int((t < 18).sum()),
                         "below16_h": int((t < 16).sum()), "above23_5_h": int((t > 23.5).sum()),
                         "compliance": _r((t >= 18).mean() * 100, 1), "area_m2": st.area})
        hours = sum(r["hours"] for r in rows)
        w = np.array([r["area_m2"] for r in rows], float)
        net = {"stations": len(rows), "hours": hours,
               "compliance_station_hours": _r(sum(r["hours"] * r["compliance"] / 100 for r in rows) / hours * 100, 1) if hours else None,
               "mean_area_weighted": _r(float(np.average([r["mean"] for r in rows], weights=w))) if rows else None}
        # 当前时刻各户估算室温分布（站典型室温 + 楼栋偏差 + 户位置修正，非实测）
        snap = self.engine.snapshot["stations"]
        est = [self.md.room_temp(c, snap[c["station_id"]]["tin"]) for c in self.md.customers.values()
               if c["station_id"] in {r["station_id"] for r in rows} and snap[c["station_id"]]["online"]
               and c["account"]["status"] != "报停"]
        bins = [(-99, 16), (16, 18), (18, 20), (20, 22), (22, 23.5), (23.5, 99)]
        labels = ["<16", "16–18", "18–20", "20–22", "22–23.5", ">23.5"]
        dist = [{"range": lbl, "households": int(sum(1 for v in est if lo <= v < hi))} for (lo, hi), lbl in zip(bins, labels)]
        return {"scope": scope, "days": days, "network": net, "stations": sorted(rows, key=lambda r: r["compliance"]),
                "households_now": {"total": len(est), "below18": int(sum(1 for v in est if v < 18)), "distribution": dist,
                                   "note": "按站典型室温与楼栋、户位置修正估算，不是逐户实测"},
                "method": "典型室温为站内室温采集点平均（POL-02 §2）；达标率 = 室温 ≥18℃ 的小时占比；全网达标率按站时加权"}


def _r(v, n=2):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else round(f, n)
