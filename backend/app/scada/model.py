"""标准点表（物模型）：点位名统一为 {对象ID}.{指标}，与平台实时快照字段一致（见对接指南第 3 节）。

种子点表为每个热源片区建一个网关（GW-HS01…），现场位号按“站简称.通道”合成，实施时用实际位号替换
（或用 onboard_map_points 辅助映射）。
"""
from __future__ import annotations

from ..config import SOURCES, STATIONS

# 指标 -> (名称, 单位, 量程下限, 量程上限, 读写, 回读点, 通道前缀)
STATION_POINTS: dict[str, tuple] = {
    "ts1": ("一次供水温度", "℃", 0, 150, "r", None, "AI"),
    "tr1": ("一次回水温度", "℃", 0, 120, "r", None, "AI"),
    "p1s": ("一次供水压力", "MPa", 0, 2.5, "r", None, "AI"),
    "p1r": ("一次回水压力", "MPa", 0, 2.5, "r", None, "AI"),
    "g1": ("一次流量", "t/h", 0, 1000, "r", None, "AI"),
    "q1_mw": ("一次热功率", "MW", 0, 50, "r", None, "AI"),
    "heat_gj_total": ("累计热量", "GJ", 0, 1e9, "r", None, "CNT"),
    "ts2": ("二次供水温度", "℃", 0, 100, "r", None, "AI"),
    "tr2": ("二次回水温度", "℃", 0, 100, "r", None, "AI"),
    "p2s": ("二次供水压力", "MPa", 0, 1.6, "r", None, "AI"),
    "p2r": ("二次回水压力", "MPa", 0, 1.6, "r", None, "AI"),
    "g2": ("二次流量", "t/h", 0, 2000, "r", None, "AI"),
    "valve": ("调节阀开度反馈", "%", 0, 100, "r", None, "AI"),
    "pump_freq": ("循环泵运行频率", "Hz", 0, 50, "r", None, "AI"),
    "pump_kw": ("循环泵功率", "kW", 0, 500, "r", None, "AI"),
    "pump_run": ("循环泵运行状态", "", 0, 1, "r", None, "DI"),
    "makeup_tph": ("补水流量", "t/h", 0, 20, "r", None, "AI"),
    "water_total": ("累计补水量", "t", 0, 1e9, "r", None, "CNT"),
    "tank_level": ("软化水箱液位", "m", 0, 5, "r", None, "AI"),
    "elec_total": ("累计电量", "kWh", 0, 1e10, "r", None, "CNT"),
    "tin": ("典型室温", "℃", -10, 40, "r", None, "AI"),
    "remote": ("远程/就地状态", "", 0, 1, "r", None, "DI"),
    "plc_fault": ("控制器故障", "", 0, 1, "r", None, "DI"),
    "ts2_set": ("当前二次供温目标", "℃", 0, 100, "r", None, "AI"),
    # 控制点：写入设定，回读同名点
    "mode": ("控制模式", "", None, None, "rw", "mode", "MV"),
    "curve": ("气候补偿曲线（8点）", "℃", 20, 80, "rw", "curve", "MV"),
    "ts2_sp": ("二次供温设定", "℃", 20, 80, "rw", "ts2_sp", "AO"),
    "valve_sp": ("调节阀开度设定", "%", 0, 100, "rw", "valve_sp", "AO"),
    "pump_freq_sp": ("循环泵频率设定", "Hz", 30, 50, "rw", "pump_freq_sp", "AO"),
}
SOURCE_POINTS: dict[str, tuple] = {
    "ts1": ("出口供水温度", "℃", 0, 150, "r", None, "AI"),
    "tr1": ("回水温度", "℃", 0, 120, "r", None, "AI"),
    "p_s": ("出口供水压力", "MPa", 0, 2.5, "r", None, "AI"),
    "p_r": ("回水压力", "MPa", 0, 2.5, "r", None, "AI"),
    "g": ("循环流量", "t/h", 0, 20000, "r", None, "AI"),
    "heat_mw": ("热功率", "MW", 0, 300, "r", None, "AI"),
    "heat_gj_total": ("累计热量", "GJ", 0, 1e10, "r", None, "CNT"),
    "pump_kw": ("循环泵总功率", "kW", 0, 5000, "r", None, "AI"),
    "makeup_tph": ("补水流量", "t/h", 0, 100, "r", None, "AI"),
    "elec_total": ("累计电量", "kWh", 0, 1e11, "r", None, "CNT"),
}
SOURCE_KIND_POINTS: dict[str, dict[str, tuple]] = {
    "chp": {"steam_tph": ("抽汽流量", "t/h", 0, 500, "r", None, "AI"),
            "steam_p": ("抽汽压力", "MPa", 0, 2, "r", None, "AI"),
            "steam_t": ("抽汽温度", "℃", 0, 400, "r", None, "AI")},
    "gas": {"gas_nm3h": ("燃气流量", "Nm³/h", 0, 20000, "r", None, "AI"),
            "eff": ("综合效率", "%", 0, 110, "r", None, "AI")},
    "heatpump": {"hp_mw": ("热泵制热功率", "MW", 0, 50, "r", None, "AI"),
                 "eb_mw": ("电极锅炉功率", "MW", 0, 50, "r", None, "AI"),
                 "tank_dis_mw": ("蓄热罐放热功率", "MW", 0, 50, "r", None, "AI"),
                 "tank_soc": ("蓄热罐蓄热率", "%", 0, 100, "r", None, "AI"),
                 "cop": ("热泵 COP", "", 0, 10, "r", None, "AI"),
                 "power_kw": ("用电功率", "kW", 0, 100000, "r", None, "AI")},
}
UNIT_POINTS = {"running": ("运行状态", "", 0, 1, "r", None, "DI"), "load": ("负荷率", "%", 0, 120, "r", None, "AI"),
               "freq": ("运行频率", "Hz", 0, 50, "r", None, "AI")}
NET_POINTS = {"tout": ("室外温度", "℃", -50, 50, "r", None, "AI")}

WRITE_METRICS = {k for k, v in STATION_POINTS.items() if v[4] == "rw"}
# 调控草案中的参数 -> 写入点
OVERRIDE_TO_METRIC = {"mode": "mode", "curve": "curve", "ts2_fixed": "ts2_sp", "valve_set": "valve_sp", "freq": "pump_freq_sp"}


def gateway_of_source(source_id: str) -> str:
    return f"GW-{source_id}"


def _row(tag, object_id, metric, gw, spec, ch_no, short):
    name, unit, lo, hi, rw, rb, ch = spec
    return {"tag": tag, "object_id": object_id, "metric": metric, "gateway_id": gw,
            "field_tag": f"{short}.{ch}_{ch_no:03d}", "description": name, "unit": unit, "scale": 1.0, "offset": 0.0,
            "range_lo": lo, "range_hi": hi, "rw": rw, "readback": f"{object_id}.{rb}" if rb else None,
            "period_s": 5 if ch != "CNT" else 60, "confirmed": True}


def seed_points() -> list[dict]:
    rows = []
    for src in SOURCES:
        gw = gateway_of_source(src.id)
        short = f"{src.id}"
        n = 0
        specs = {**SOURCE_POINTS, **SOURCE_KIND_POINTS.get(src.kind, {})}
        for m, spec in specs.items():
            n += 1
            rows.append(_row(f"{src.id}.{m}", src.id, m, gw, spec, n, short))
        for u in src.units:
            for m, spec in UNIT_POINTS.items():
                if m == "freq" and u["type"] != "pump":
                    continue
                n += 1
                rows.append(_row(f"{src.id}.{u['id']}.{m}", src.id, f"{u['id']}.{m}", gw,
                                 (u["name"] + spec[0],) + spec[1:], n, short))
        for st in STATIONS:
            if st.source_id != src.id:
                continue
            k = 0
            for m, spec in STATION_POINTS.items():
                k += 1
                rows.append(_row(f"{st.id}.{m}", st.id, m, gw, spec, k, f"{st.id}_PLC"))
    # 室外温度由热电厂网关（第一个网关）上报
    rows.append(_row("NET.tout", "NET", "tout", gateway_of_source(SOURCES[0].id), NET_POINTS["tout"], 1, "WEATHER"))
    return rows


def seed_gateways() -> list[dict]:
    return [{"gateway_id": gateway_of_source(s.id), "name": f"{s.name}采集网关", "sources": [s.id],
             "push_url": None, "status": "never", "version": None, "data": {}} for s in SOURCES]
