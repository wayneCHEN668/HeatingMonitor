"""接入实施类工具（设计文档第八节）：onboard_map_points、onboard_check_data_quality。

点位映射：根据现场位号与点位描述中的关键词（中英文、常见缩写）、单位和量程，给每个原始点推荐标准点位，
附置信度和备选；单位不同时给出换算系数（如 kPa→MPa 0.001）。置信度低、有歧义或多个原始点争同一标准点时标为“需人工确认”。
映射只有经人工确认才写入点表（R2）。关键词表是规则，不是统计模型；对没见过的命名习惯准确率会下降。

数据质量体检：完整率、长时间不变（卡死）、跳变（稳健 z 分数）、超量程、物理矛盾（供温低于回温、一次侧低于二次侧、
一/二次热量不平衡）；SCADA 模式下还检查原始采样的新鲜度与质量码。
"""
from __future__ import annotations

import difflib
import re
from datetime import timedelta

import numpy as np

from ..config import SOURCE_BY_ID, STATION_BY_ID
from ..sim.history import now_local
from ..scada.model import SOURCE_POINTS, STATION_POINTS

SYNONYMS: dict[str, list[str]] = {
    "ts1": ["一次供水温度", "一次供温", "一供温", "一网供水温度", "一网供温", "一次侧供水温度", "t1g", "ts1", "pri supply temp"],
    "tr1": ["一次回水温度", "一次回温", "一回温", "一网回水温度", "一网回温", "一次侧回水温度", "t1h", "tr1", "pri return temp"],
    "p1s": ["一次供水压力", "一供压", "一网供水压力", "一次侧供水压力", "p1g", "p1s", "pri supply press"],
    "p1r": ["一次回水压力", "一回压", "一网回水压力", "一次侧回水压力", "p1h", "p1r", "pri return press"],
    "g1": ["一次流量", "一次侧流量", "一网流量", "一次瞬时流量", "f1", "g1", "pri flow"],
    "q1_mw": ["热功率", "瞬时热量", "热量表功率", "热表功率", "q1", "heat power"],
    "heat_gj_total": ["累计热量", "累积热量", "热量累计", "热表累计", "heat total", "总热量"],
    "ts2": ["二次供水温度", "二次供温", "二供温", "二网供水温度", "二网供温", "二次侧供水温度", "t2g", "ts2", "sec supply temp"],
    "tr2": ["二次回水温度", "二次回温", "二回温", "二网回水温度", "二网回温", "二次侧回水温度", "t2h", "tr2", "sec return temp"],
    "p2s": ["二次供水压力", "二供压", "二网供水压力", "二次侧供水压力", "p2g", "p2s", "sec supply press"],
    "p2r": ["二次回水压力", "二回压", "二网回水压力", "二次侧回水压力", "p2h", "p2r", "sec return press"],
    "g2": ["二次流量", "二次侧流量", "二网流量", "f2", "g2", "sec flow"],
    "valve": ["阀门开度反馈", "阀位反馈", "调节阀开度", "阀门反馈", "阀位", "valve fb", "valve position", "vfb"],
    "valve_sp": ["阀门开度设定", "阀位给定", "阀门给定", "阀门设定", "valve sp", "valve set"],
    "pump_freq": ["循环泵频率", "泵频率反馈", "变频器频率", "运行频率", "pump freq", "hz fb"],
    "pump_freq_sp": ["频率给定", "频率设定", "泵频率设定", "freq sp"],
    "pump_kw": ["循环泵功率", "泵功率", "pump power"],
    "pump_run": ["循环泵运行", "泵运行状态", "运行信号", "pump run"],
    "makeup_tph": ["补水流量", "补水瞬时流量", "补水量", "makeup flow"],
    "water_total": ["累计补水", "补水累计", "补水总量", "水表累计"],
    "tank_level": ["水箱液位", "软化水箱", "液位", "tank level"],
    "elec_total": ["累计电量", "电度", "有功电能", "电能累计", "kwh total"],
    "tin": ["室温", "典型室温", "室内温度", "room temp"],
    "remote": ["远程就地", "远程/就地", "远方就地", "就地远程", "remote"],
    "plc_fault": ["控制器故障", "plc故障", "plc fault", "系统故障"],
    "ts2_set": ["供温目标", "目标供温", "供温计算值"],
    "ts2_sp": ["二次供温设定", "供温设定", "供温给定", "ts2 sp"],
    "mode": ["控制模式", "运行模式", "调节模式", "mode"],
    "curve": ["气候补偿曲线", "补偿曲线", "曲线"],
}
UNIT_FAMILY = {"℃": "temp", "°c": "temp", "degc": "temp", "c": "temp", "mpa": "press", "kpa": "press", "bar": "press",
               "t/h": "flow", "m3/h": "flow", "m³/h": "flow", "%": "pct", "hz": "hz", "kw": "power", "mw": "power",
               "gj": "energy", "kwh": "elec", "m": "length", "t": "mass", "": "none"}
SCALE = {("kpa", "mpa"): 0.001, ("bar", "mpa"): 0.1, ("kw", "mw"): 0.001, ("mw", "kw"): 1000.0}


class OnboardError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _norm(s: str) -> str:
    return re.sub(r"[\s_\-./（）()]+", " ", (s or "").lower()).strip()


def _unit(u: str) -> str:
    return (u or "").strip().lower().replace("°c", "℃") if (u or "").strip().lower() not in ("°c", "degc") else "℃"


def _metric_specs(object_id: str) -> dict[str, tuple]:
    if object_id in STATION_BY_ID:
        return STATION_POINTS
    if object_id in SOURCE_BY_ID:
        return SOURCE_POINTS
    raise OnboardError("BAD_OBJECT", f"对象 {object_id} 不存在")


def suggest_mapping(object_id: str, raw: list[dict]) -> dict:
    specs = _metric_specs(object_id)
    if not raw or len(raw) > 500:
        raise OnboardError("BAD_INPUT", "原始点位 1–500 个，每个含 field_tag，可带 description、unit、range")
    out = []
    for p in raw:
        ft = str(p.get("field_tag", "")).strip()
        desc = str(p.get("description", ""))
        text = _norm(f"{ft} {desc}")
        u = _unit(p.get("unit", ""))
        rng = p.get("range")
        cands = []
        for m, spec in specs.items():
            syns = SYNONYMS.get(m, [m])
            kw = max((len(s) / 6 if _norm(s) in text else 0) for s in syns)
            kw = min(kw, 1.0)
            fuzzy = max(difflib.SequenceMatcher(None, _norm(desc), _norm(s)).ratio() for s in syns) if desc else 0
            score = max(kw, 0.8 * fuzzy)
            mu = (spec[1] or "").lower()
            fam_raw, fam_std = UNIT_FAMILY.get(u, "other"), UNIT_FAMILY.get(mu, "other")
            if u and mu:
                score += 0.15 if fam_raw == fam_std else -0.4
            if isinstance(rng, (list, tuple)) and len(rng) == 2 and spec[2] is not None and fam_raw == fam_std:
                sc = SCALE.get((u, mu), 1.0)
                lo, hi = rng[0] * sc, rng[1] * sc
                if lo >= spec[2] - 1e-9 and hi <= spec[3] * 1.5:
                    score += 0.05
            cands.append((score, m))
        cands.sort(reverse=True)
        (s1, m1), (s2, _) = cands[0], cands[1]
        conf = max(0.0, min(1.0, s1))
        spec = specs[m1]
        scale = SCALE.get((u, (spec[1] or "").lower()), 1.0)
        status = "auto" if conf >= 0.6 and s1 - s2 >= 0.15 else "review"
        out.append({"field_tag": ft, "description": desc, "unit": p.get("unit", ""),
                    "suggestion": {"tag": f"{object_id}.{m1}", "metric": m1, "label": spec[0], "unit": spec[1],
                                   "scale": scale, "offset": 0.0, "confidence": round(conf, 2)},
                    "alternatives": [{"metric": m, "label": specs[m][0], "score": round(max(s, 0), 2)} for s, m in cands[1:3]],
                    "status": status, "reasons": ([] if status == "auto" else
                                                  ["置信度低" if conf < 0.6 else "与第二候选差距小，有歧义"])})
    # 多个原始点争同一标准点：只保留置信度最高的为 auto，其余需确认
    best: dict[str, int] = {}
    for i, x in enumerate(out):
        m = x["suggestion"]["metric"]
        if m in best:
            j = best[m]
            lo = i if out[i]["suggestion"]["confidence"] < out[j]["suggestion"]["confidence"] else j
            out[lo]["status"] = "review"
            out[lo]["reasons"].append(f"与 {out[j if lo == i else i]['field_tag']} 争同一标准点")
            if lo == j:
                best[m] = i
        else:
            best[m] = i
    mapped = {x["suggestion"]["metric"] for x in out}
    missing = [m for m, spec in specs.items() if m not in mapped and m in ("ts1", "tr1", "p1s", "p1r", "g1", "ts2", "tr2",
                                                                         "p2s", "p2r", "valve", "tin", "remote")]
    return {"object_id": object_id, "points": out,
            "summary": {"total": len(out), "auto": sum(1 for x in out if x["status"] == "auto"),
                        "review": sum(1 for x in out if x["status"] == "review"), "missing_required": missing},
            "method": "关键词（中英文、缩写）匹配 + 描述模糊匹配 + 单位族一致性 + 量程合理性；置信度 ≥0.6 且领先第二候选 ≥0.15 才自动采纳"}


class QualityService:
    def __init__(self, store, engine, ingest=None):
        self.store, self.engine, self.ingest = store, engine, ingest

    def check(self, object_id: str, days: int = 7) -> dict:
        if object_id in STATION_BY_ID:
            df = self.store.stations[object_id]
            specs = STATION_POINTS
        elif object_id in SOURCE_BY_ID:
            df = self.store.sources[object_id]
            specs = SOURCE_POINTS
        else:
            raise OnboardError("BAD_OBJECT", f"对象 {object_id} 不存在")
        end = now_local().replace(minute=0, second=0, microsecond=0)
        start = end - timedelta(days=days)
        w = df.loc[(df.index >= start) & (df.index < end)]
        expected = int((end - start).total_seconds() // 3600)
        issues, metrics = [], []
        cols = [c for c in w.columns if c in specs or c in ("tin", "heat_mw", "q2_mw", "water_t", "elec_kwh")]
        for c in cols:
            s = w[c].astype(float)
            n = int(s.notna().sum())
            comp = n / expected if expected else 0
            vals = s.dropna().round(3).to_numpy()
            run = longest = 1
            for i in range(1, len(vals)):
                run = run + 1 if vals[i] == vals[i - 1] else 1
                longest = max(longest, run)
            d = np.diff(vals)
            mad = np.median(np.abs(d - np.median(d))) if len(d) else 0
            jumps = int((np.abs(d - np.median(d)) > 8 * max(mad, 1e-6) * 1.4826).sum()) if len(d) > 10 and mad > 0 else 0
            spec = specs.get(c)
            out_rng = int(((s < spec[2]) | (s > spec[3])).sum()) if spec and spec[2] is not None else 0
            metrics.append({"metric": c, "label": (spec[0] if spec else c), "completeness": round(comp * 100, 1),
                            "flatline_h": int(longest) if len(vals) else 0, "jumps": jumps, "out_of_range": out_rng})
            if comp < 0.95:
                issues.append({"severity": 2, "metric": c, "text": f"{c} 完整率 {comp * 100:.0f}%"})
            if longest >= 12 and c not in ("pump_freq", "curve_offset", "ts2_set"):
                issues.append({"severity": 2, "metric": c, "text": f"{c} 连续 {longest} 小时数值不变，疑似卡死"})
            if jumps > max(3, len(vals) * 0.02):
                issues.append({"severity": 3, "metric": c, "text": f"{c} 跳变 {jumps} 次"})
            if out_rng:
                issues.append({"severity": 2, "metric": c, "text": f"{c} 超量程 {out_rng} 小时"})
        phys = []
        if {"ts1", "tr1"} <= set(w.columns):
            phys.append(("一次供温低于回温", int((w["ts1"] < w["tr1"]).sum())))
        if {"ts2", "tr2"} <= set(w.columns):
            phys.append(("二次供温低于回温", int((w["ts2"] < w["tr2"]).sum())))
        if {"ts1", "ts2"} <= set(w.columns):
            phys.append(("一次供温低于二次供温", int((w["ts1"] < w["ts2"]).sum())))
        if {"q1_mw", "q2_mw"} <= set(w.columns):
            dev = (w["q1_mw"] - w["q2_mw"]).abs() / w["q2_mw"].clip(lower=0.05)
            phys.append(("一/二次侧热量偏差超过 10%", int((dev > 0.10).sum())))
        for name, h in phys:
            if h > 0:
                issues.append({"severity": 1 if "低于" in name else 2, "metric": "physics", "text": f"{name}：{h} 小时"})
        raw = None
        if self.ingest is not None and hasattr(self.engine, "latest"):
            import time
            tags = [t for t, p in self.ingest.points.items() if p["object_id"] == object_id]
            now = time.time()
            stale = [t for t in tags if t not in self.engine.latest or now - self.engine.latest[t]["rx"] > 300]
            bad = [t for t in tags if t in self.engine.latest and self.engine.latest[t]["q"] != "good"]
            raw = {"points": len(tags), "stale_5min": len(stale), "not_good": len(bad), "stale_samples": stale[:10]}
            if tags and len(stale) == len(tags):
                issues.append({"severity": 1, "metric": "raw", "text": "5 分钟内没有收到该对象的任何采样"})
            elif stale:
                issues.append({"severity": 3, "metric": "raw", "text": f"{len(stale)} 个点位 5 分钟内无采样"})
        score = max(0, 100 - sum({1: 25, 2: 10, 3: 4}[i["severity"]] for i in issues))
        return {"object_id": object_id, "days": days, "expected_hours": expected, "score": score,
                "grade": "良好" if score >= 85 else "一般" if score >= 60 else "差", "issues": issues,
                "metrics": metrics, "physics": [{"check": n, "hours": h} for n, h in phys], "raw": raw,
                "method": "完整率按期望小时数；卡死 = 连续 ≥12 小时数值完全不变；跳变 = 逐时差分的稳健 z 分数 >8；"
                          "量程取点表；物理一致性检查供回温、一二次侧温度与热量平衡"}
