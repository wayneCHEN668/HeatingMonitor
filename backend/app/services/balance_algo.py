"""二网平衡的调节算法（纯函数，docs/二网平衡设计.md 第 3 节）。

偏差 = (单元回温 − 偏移) − 全体均值；高于均值关小，低于均值开大。最不利点恒为 100%。
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, fields

RESPONSE_MIN = 30.0          # 回温对阀位变化的主要响应时间（用于周期缩放和超调抑制）
MIN_FLOW_RATIO = 0.25        # 流量低于设计值的这一比例视为异常（堵塞、阀门卡死）
FREEZE_TR, FREEZE_TOUT = 25.0, -10.0
STABLE_HYSTERESIS = 1.2      # 稳态后标准差超过目标的这一倍数才重新调节


@dataclass
class Settings:
    interval_min: int = 30
    observe_h: float = 2.0
    std_target_c: float = 1.5
    deadband_c: float = 0.5
    gain_pct_per_c: float = 8.0
    max_step_pct: float = 10.0
    min_open_pct: float = 20.0
    stable_cycles: int = 3
    mode: str = "auto"                   # auto 自动执行 | advisory 建议，人工确认后下发

    def to_dict(self) -> dict:
        return asdict(self)


RANGES = {"interval_min": (10, 60), "observe_h": (1, 3), "std_target_c": (0.5, 5), "deadband_c": (0.1, 2),
          "gain_pct_per_c": (1, 30), "max_step_pct": (1, 25), "min_open_pct": (10, 60), "stable_cycles": (1, 10)}
SETTING_LABEL = {"interval_min": "调节间隔(分钟)", "observe_h": "观察时长(小时)", "std_target_c": "标准差目标(℃)",
                 "deadband_c": "死区(℃)", "gain_pct_per_c": "增益(%/℃)", "max_step_pct": "单次最大步长(%)",
                 "min_open_pct": "最小开度(%)", "stable_cycles": "稳态判定周期数", "mode": "执行方式"}


def validate(values: dict) -> dict:
    """校验并归一化一组参数修改；超范围直接拒绝，不静默截断。"""
    names = {f.name for f in fields(Settings)}
    out: dict = {}
    for k, v in values.items():
        if k not in names:
            raise ValueError(f"未知参数 {k}")
        if k == "mode":
            if v not in ("auto", "advisory"):
                raise ValueError("执行方式只能是 auto（自动执行）或 advisory（建议模式）")
            out[k] = v
            continue
        lo, hi = RANGES[k]
        try:
            x = float(v)
        except (TypeError, ValueError):
            raise ValueError(f"{SETTING_LABEL[k]}须为数字") from None
        if not (math.isfinite(x) and lo <= x <= hi):
            raise ValueError(f"{SETTING_LABEL[k]}须在 {lo}–{hi} 之间")
        out[k] = int(round(x)) if k in ("interval_min", "stable_cycles") else x
    return out


def check_reading(online: bool, tg: float | None, tr: float | None, flow: float | None, design_flow: float) -> str:
    """返回异常原因；正常返回空串。“最不利点但正常”中的“正常”即此判定。"""
    if not online or tg is None or tr is None or flow is None:
        return "热量表离线"
    if flow < design_flow * MIN_FLOW_RATIO:
        return "流量过低，疑似堵塞或阀门故障"
    if not 20.0 <= tr <= tg - 1.0:
        return "回温超出合理范围"
    if tg - tr > 30.0:
        return "供回温差过大"
    return ""


def statistics(adjusted: dict[str, float]) -> tuple[float | None, float | None, float | None, dict[str, float]]:
    """adjusted：单元 → 回温−偏移。返回 (均值, 总体标准差, 最大绝对偏差, 各单元偏差)。"""
    if not adjusted:
        return None, None, None, {}
    mean = sum(adjusted.values()) / len(adjusted)
    dev = {k: v - mean for k, v in adjusted.items()}
    std = math.sqrt(sum(d * d for d in dev.values()) / len(dev))
    return mean, std, max(abs(d) for d in dev.values()), dev


def pick_worst(adjusted: dict[str, float], flow_ratio: dict[str, float] | None = None) -> str | None:
    """最不利点：回温−偏移最低者；并列时取流量相对设计值更小者。"""
    if not adjusted:
        return None
    fr = flow_ratio or {}
    return min(adjusted, key=lambda k: (round(adjusted[k], 1), fr.get(k, 1.0), k))


def decide(dev: float, prev_dev: float | None, valve: float, cfg: Settings) -> tuple[float, str, str]:
    """单个单元本周期的动作。返回 (新阀位, open|close|hold, 理由)。"""
    if abs(dev) <= cfg.deadband_c:
        return valve, "hold", f"偏差 {dev:+.2f}℃ 在死区 ±{cfg.deadband_c}℃ 内"
    eff, note = dev, ""
    if prev_dev is not None and dev * prev_dev > 0 and abs(dev) < abs(prev_dev):
        lead = min(1.0, RESPONSE_MIN / cfg.interval_min)
        eff = dev + lead * (dev - prev_dev)                 # 按收敛速度外推，只会比当前偏差小
        if eff * dev <= 0 or abs(eff) <= cfg.deadband_c / 2:
            return valve, "hold", f"偏差 {dev:+.2f}℃ 正在快速收敛（上周期 {prev_dev:+.2f}℃），等待响应"
        note = f"，正在收敛按 {eff:+.2f}℃ 计"
    k_interval = min(1.0, max(0.4, cfg.interval_min / RESPONSE_MIN))
    k_open = max(0.25, (valve / 100.0) ** 2)
    step = max(-cfg.max_step_pct, min(cfg.max_step_pct, cfg.gain_pct_per_c * eff * k_interval * k_open))
    new = round(min(100.0, max(cfg.min_open_pct, valve - step)), 1)
    side = "高于" if dev > 0 else "低于"
    reason = f"回温{side}目标 {abs(dev):.2f}℃{note}"
    if abs(new - valve) < 0.5:
        limit = "已全开" if dev < 0 and valve >= 99.5 else "已到最小开度" if dev > 0 and valve <= cfg.min_open_pct + 0.5 else "调整量不足 0.5%"
        return valve, "hold", f"{reason}，{limit}"
    return new, ("close" if new < valve else "open"), reason
