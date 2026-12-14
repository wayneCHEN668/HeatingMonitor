"""热源设备特性模型：热泵 COP（随温度与负荷率变化）、燃气锅炉效率曲线。

参数来自 dispatch_units.toml（假设值），仿真器（sim/history.py、sim/realtime.py）与调度优化
（services/uc.py）都用这里的同一套函数，保证“仿真出来的历史数据”和“优化用的模型”一致。

热泵 COP 模型（卡诺效率法）：
    COP_满负荷 = η_c · T_c / (T_c − T_e)，T_c = 供水温度 + Δt_c，T_e = 污水温度 − Δt_e（K）
    COP = COP_满负荷 · plf(负荷率)
    污水温度 = base + k · 室外温度（限幅）
物理含义：供水温度越高（冷凝温度高）、污水越冷（蒸发温度低），温升越大，COP 越低；
卡诺 COP 是理论上限，η_c 表示实际机组达到上限的比例。
"""
from __future__ import annotations

import os
import tomllib
from functools import lru_cache
from pathlib import Path

import numpy as np

CONFIG_PATH = Path(__file__).resolve().parent / "dispatch_units.toml"
K0 = 273.15


class PlantConfigError(ValueError):
    def __init__(self, message: str):
        super().__init__(message)
        self.code, self.message = "BAD_CONFIG", message


def config_path(path: str | os.PathLike | None = None) -> Path:
    return Path(path or os.environ.get("HEATNET_DISPATCH_CONFIG") or CONFIG_PATH)


@lru_cache(maxsize=8)
def _load(p: str, mtime: float) -> dict:
    with open(p, "rb") as f:
        cfg = tomllib.load(f)
    validate(cfg)
    cfg["_path"] = p
    return cfg


def load_config(path: str | os.PathLike | None = None) -> dict:
    p = config_path(path)
    if not p.exists():
        raise PlantConfigError(f"设备特性配置文件不存在：{p}")
    try:
        return _load(str(p), p.stat().st_mtime)
    except tomllib.TOMLDecodeError as e:
        raise PlantConfigError(f"设备特性配置文件格式错误：{e}") from None


def _curve(pts, name: str, lo: float, hi: float):
    a = np.asarray(pts, float)
    if a.ndim != 2 or a.shape[1] != 2 or len(a) < 2:
        raise PlantConfigError(f"{name} 应为至少两个 [负荷率, 值] 点")
    if np.any(np.diff(a[:, 0]) <= 0) or a[0, 0] <= 0 or a[-1, 0] != 1.0:
        raise PlantConfigError(f"{name} 的负荷率须严格递增、大于 0，且最后一点为 1.0")
    if np.any(a[:, 1] < lo) or np.any(a[:, 1] > hi):
        raise PlantConfigError(f"{name} 的取值应在 [{lo}, {hi}] 之间")
    return a


def validate(cfg: dict):
    hp = cfg.get("heatpump_model") or {}
    if not 0 < float(hp.get("eta_carnot", 0)) < 1:
        raise PlantConfigError("heatpump_model.eta_carnot 应在 (0, 1) 之间")
    if float(hp.get("cond_approach_k", -1)) < 0 or float(hp.get("evap_approach_k", -1)) < 0:
        raise PlantConfigError("heatpump_model 的换热端差不能为负")
    if not 1.0 <= float(hp.get("cop_min", 0)) < float(hp.get("cop_max", 0)):
        raise PlantConfigError("heatpump_model 应满足 1 ≤ cop_min < cop_max")
    _curve(hp.get("plf"), "heatpump_model.plf", 0.3, 1.5)
    st = hp.get("source_temp") or {}
    for k in ("base_c", "per_tout", "min_c", "max_c"):
        if k not in st:
            raise PlantConfigError(f"heatpump_model.source_temp 缺少 {k}")
    if st["min_c"] > st["max_c"]:
        raise PlantConfigError("heatpump_model.source_temp 的 min_c 大于 max_c")
    _curve((cfg.get("boiler_model") or {}).get("eff"), "boiler_model.eff", 0.5, 1.0)
    if not 0.5 <= float((cfg.get("eboiler_model") or {}).get("eff", 0)) <= 1.0:
        raise PlantConfigError("eboiler_model.eff 应在 [0.5, 1] 之间")
    for uid, u in (cfg.get("units") or {}).items():
        if not 0 <= float(u.get("min_load", 0)) < 1:
            raise PlantConfigError(f"units.{uid}.min_load 应在 [0, 1) 之间")
        for k in ("start_cost_yuan", "min_up_h", "min_down_h"):
            if float(u.get(k, 0)) < 0:
                raise PlantConfigError(f"units.{uid}.{k} 不能为负")
    for sid, s in (cfg.get("storage") or {}).items():
        if float(s.get("capacity_mwh", 0)) <= 0 or float(s.get("max_power_mw", 0)) <= 0 or not 0 < float(s.get("eta", 0)) <= 1:
            raise PlantConfigError(f"storage.{sid} 的容量、功率须为正，效率在 (0, 1] 之间")


# ---------------------------------------------------------------- 热泵
def source_temp(tout, cfg: dict | None = None) -> np.ndarray:
    st = (cfg or load_config())["heatpump_model"]["source_temp"]
    return np.clip(st["base_c"] + st["per_tout"] * np.asarray(tout, float), st["min_c"], st["max_c"])


def carnot_cop(t_supply, t_source, cfg: dict | None = None) -> np.ndarray:
    """理论上限：T_c / (T_c − T_e)。"""
    hp = (cfg or load_config())["heatpump_model"]
    tc = np.asarray(t_supply, float) + hp["cond_approach_k"] + K0
    te = np.asarray(t_source, float) - hp["evap_approach_k"] + K0
    return tc / np.maximum(tc - te, 1.0)


def cop_full(t_supply, t_source, cfg: dict | None = None) -> np.ndarray:
    hp = (cfg or load_config())["heatpump_model"]
    return np.clip(hp["eta_carnot"] * carnot_cop(t_supply, t_source, cfg), hp["cop_min"], hp["cop_max"])


def plf(r, cfg: dict | None = None) -> np.ndarray:
    a = np.asarray((cfg or load_config())["heatpump_model"]["plf"], float)
    return np.interp(np.asarray(r, float), a[:, 0], a[:, 1])


def hp_cop(t_supply, tout, r=1.0, cfg: dict | None = None) -> np.ndarray:
    """仿真器用：给定供水温度、室外温度、负荷率时的实际 COP。"""
    cfg = cfg or load_config()
    return cop_full(t_supply, source_temp(tout, cfg), cfg) * plf(r, cfg)


# ---------------------------------------------------------------- 锅炉
def boiler_eff(r, cfg: dict | None = None) -> np.ndarray:
    a = np.asarray((cfg or load_config())["boiler_model"]["eff"], float)
    return np.interp(np.asarray(r, float), a[:, 0], a[:, 1])


def eboiler_eff(cfg: dict | None = None) -> float:
    return float((cfg or load_config())["eboiler_model"]["eff"])
