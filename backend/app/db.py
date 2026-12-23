"""数据库层（SQLAlchemy Core）。

默认 SQLite（文件在 HEATNET_DATA_DIR/heatnet.db，零配置即可运行）；生产环境用 PostgreSQL：
    HEATNET_DB_URL=postgresql+psycopg://user:pass@host:5432/heatnet

表分五类：
  · 台账（asset_*、gateways、points）：热源、热力站、设备、楼栋、住户、维修人员、采集网关与点表；
  · 时序（ts_*）：热力站/热源逐时宽表（统计、AI、报告都基于它），以及网关上报的原始采样（短期保留）；
  · 运行（users、agent_tokens、drafts、commands、audit_log、alarm_log、breaker_*、gateway_commands）；
  · 业务（workorders、handoffs、service_requests、notices、reports、viz）；
  · 二网平衡（balance_*：单元配置、参数、运行、采样、周期、动作、稳态记录）。
业务记录采用“关键列 + data JSON”的形式：关键列用于查询和索引，data 保存完整记录，便于字段演进。
各服务启动时从库中载入、运行中写透（write-through），进程重启不丢状态。
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import pandas as pd
from sqlalchemy import (JSON, Boolean, Column, DateTime, Float, Index, Integer, MetaData, String, Table, Text,
                        create_engine, delete, event, func, select, text)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Engine

SCHEMA_VERSION = 1
JSONT = JSON().with_variant(JSONB(), "postgresql")
metadata = MetaData()


def _doc(name: str, pk: str, *cols: Column, indexes: Iterable[tuple[str, ...]] = ()) -> Table:
    t = Table(name, metadata, Column(pk, String(64), primary_key=True), *cols, Column("data", JSONT, nullable=False),
              Column("updated_at", DateTime, nullable=False))
    for ix in indexes:
        Index(f"ix_{name}_{'_'.join(ix)}", *[t.c[c] for c in ix])
    return t


# ---------------------------------------------------------------- 台账
asset_sources = Table(
    "asset_sources", metadata,
    Column("source_id", String(16), primary_key=True), Column("name", String(64), nullable=False),
    Column("kind", String(16), nullable=False), Column("capacity_mw", Float), Column("p_supply", Float),
    Column("p_return", Float), Column("pump_kw", Float), Column("x", Float), Column("y", Float),
    Column("data", JSONT))
asset_stations = Table(
    "asset_stations", metadata,
    Column("station_id", String(16), primary_key=True), Column("source_id", String(16), nullable=False, index=True),
    Column("name", String(64), nullable=False), Column("area_m2", Float), Column("design_index", Float),
    Column("system", String(16)), Column("autonomy", String(4)), Column("address", String(128)),
    Column("x", Float), Column("y", Float), Column("data", JSONT))
asset_equipment = Table(
    "asset_equipment", metadata,
    Column("equip_id", String(48), primary_key=True), Column("object_id", String(16), nullable=False, index=True),
    Column("type", String(24)), Column("name", String(64)), Column("cap_mw", Float), Column("data", JSONT))
asset_buildings = Table(
    "asset_buildings", metadata,
    Column("building_id", String(24), primary_key=True), Column("station_id", String(16), nullable=False, index=True),
    Column("name", String(64)), Column("floors", Integer), Column("units", Integer), Column("households", Integer),
    Column("x", Float), Column("y", Float), Column("temp_offset", Float))
asset_customers = Table(
    "asset_customers", metadata,
    Column("customer_id", String(24), primary_key=True), Column("station_id", String(16), nullable=False, index=True),
    Column("building_id", String(24), nullable=False, index=True), Column("name", String(32)),
    Column("phone", String(20), index=True), Column("address", String(128)), Column("floor", Integer),
    Column("area_m2", Float), Column("account_status", String(8)), Column("arrears_yuan", Float),
    Column("data", JSONT))
asset_staff = Table(
    "asset_staff", metadata,
    Column("staff_id", String(16), primary_key=True), Column("name", String(32)), Column("team", String(32)),
    Column("skills", JSONT), Column("base_station", String(16)), Column("on_shift", Boolean))
gateways = Table(
    "gateways", metadata,
    Column("gateway_id", String(32), primary_key=True), Column("name", String(64)),
    Column("sources", JSONT, nullable=False), Column("push_url", String(256)), Column("status", String(16)),
    Column("last_heartbeat", DateTime), Column("version", String(32)), Column("data", JSONT),
    Column("created_at", DateTime))
points = Table(
    "points", metadata,
    Column("tag", String(64), primary_key=True), Column("object_id", String(16), nullable=False, index=True),
    Column("metric", String(48), nullable=False), Column("gateway_id", String(32), index=True),
    Column("field_tag", String(96)), Column("description", String(128)), Column("unit", String(16)),
    Column("scale", Float), Column("offset", Float), Column("range_lo", Float), Column("range_hi", Float),
    Column("rw", String(2)), Column("readback", String(64)), Column("period_s", Integer),
    Column("confirmed", Boolean), Column("updated_at", DateTime))

# ---------------------------------------------------------------- 时序（逐时宽表）
STATION_METRICS = ["tout", "ts1", "tr1", "tr1_true", "p1s", "p1r", "g1", "ts2", "tr2", "p2s", "p2r", "g2", "ts2_set",
                   "valve", "tin", "pump_freq", "heat_mw", "heat_gj", "q1_mw", "q2_mw", "elec_kwh", "water_t",
                   "curve_offset"]
SOURCE_METRICS = ["tout", "ts1", "tr1", "g", "p_s", "p_r", "heat_mw", "heat_gj", "elec_kwh", "water_t", "gas_nm3",
                  "steam_t", "hp_mw", "eb_mw", "tank_dis_mw", "tank_soc", "cost_yuan"]
ts_station_hourly = Table(
    "ts_station_hourly", metadata,
    Column("station_id", String(16), primary_key=True), Column("ts", DateTime, primary_key=True),
    Column("season", String(8)), Column("valve_sat", Boolean), *[Column(m, Float) for m in STATION_METRICS])
ts_source_hourly = Table(
    "ts_source_hourly", metadata,
    Column("source_id", String(16), primary_key=True), Column("ts", DateTime, primary_key=True),
    Column("season", String(8)), *[Column(m, Float) for m in SOURCE_METRICS])
ts_raw = Table(
    "ts_raw", metadata,
    Column("tag", String(64), primary_key=True), Column("ts", DateTime, primary_key=True),
    Column("value", Float), Column("text_value", String(64)), Column("quality", String(10)),
    Column("gateway_id", String(32)))
Index("ix_ts_raw_ts", ts_raw.c.ts)
ingest_batches = Table(
    "ingest_batches", metadata,
    Column("gateway_id", String(32), primary_key=True), Column("seq", Integer, primary_key=True),
    Column("kind", String(16)), Column("received_at", DateTime), Column("accepted", Integer))

# ---------------------------------------------------------------- 运行
users = Table(
    "users", metadata,
    Column("username", String(32), primary_key=True), Column("name", String(32), nullable=False),
    Column("role", String(24), nullable=False), Column("sources", JSONT), Column("pw_hash", String(128), nullable=False),
    Column("salt", String(64), nullable=False), Column("active", Boolean, nullable=False, default=True),
    Column("created_at", DateTime), Column("updated_at", DateTime))
agent_tokens = _doc("agent_tokens", "jti", Column("owner", String(32), index=True), Column("kind", String(16)),
                    Column("revoked", Boolean), Column("expires_at", DateTime))
revoked_tokens = Table("revoked_tokens", metadata, Column("jti", String(64), primary_key=True),
                       Column("revoked_at", DateTime), Column("expires_at", DateTime))
drafts = _doc("drafts", "draft_id", Column("station_id", String(16)), Column("status", String(24)),
              Column("created_at", String(32)), indexes=[("station_id",), ("status",)])
commands = _doc("commands", "command_id", Column("station_id", String(16)), Column("status", String(24)),
                Column("executed_at", String(32)), indexes=[("station_id",), ("executed_at",)])
audit_log = Table(
    "audit_log", metadata,
    Column("id", String(16), primary_key=True), Column("ts", String(32), nullable=False, index=True),
    Column("action", String(32), nullable=False, index=True), Column("user", String(96)),
    Column("target", String(32), index=True), Column("result", String(64)), Column("detail", JSONT))
alarm_log = Table(
    "alarm_log", metadata,
    Column("log_id", Integer, primary_key=True, autoincrement=True), Column("alarm_id", String(48), nullable=False, index=True),
    Column("object_id", String(16), index=True), Column("level", Integer), Column("code", String(24)),
    Column("message", Text), Column("first_ts", String(32), index=True), Column("cleared_ts", String(32)),
    Column("active", Boolean), Column("data", JSONT))
breaker_state = Table("breaker_state", metadata, Column("network_id", String(16), primary_key=True),
                      Column("data", JSONT, nullable=False), Column("updated_at", DateTime))
gateway_commands = _doc("gateway_commands", "command_id", Column("gateway_id", String(32), index=True),
                        Column("station_id", String(16)), Column("status", String(16), index=True),
                        Column("issued_at", String(32)), Column("expires_at", String(32)))
meta_kv = Table("meta_kv", metadata, Column("key", String(64), primary_key=True), Column("value", JSONT),
                Column("updated_at", DateTime))

# ---------------------------------------------------------------- 业务
workorders = _doc("workorders", "workorder_id", Column("station_id", String(16)), Column("building_id", String(24)),
                  Column("customer_id", String(24)), Column("type", String(16)), Column("priority", String(8)),
                  Column("status", String(8)), Column("created_at", String(32)), Column("due_at", String(32)),
                  indexes=[("station_id",), ("status",), ("created_at",)])
handoffs = _doc("handoffs", "handoff_id", Column("station_id", String(16)), Column("status", String(8)),
                Column("created_at", String(32)))
service_requests = _doc("service_requests", "request_id", Column("station_id", String(16)),
                        Column("customer_id", String(24)), Column("status", String(8)), Column("created_at", String(32)),
                        indexes=[("created_at",)])
notices = _doc("notices", "notice_id", Column("scope_id", String(24)), Column("kind", String(8)),
               Column("status", String(8)), Column("created_at", String(32)))
reports = _doc("reports", "report_id", Column("type", String(16)), Column("scope_id", String(16)),
               Column("status", String(16)), Column("generated_at", String(32)), indexes=[("generated_at",)])
viz = _doc("viz", "viz_id", Column("owner", String(32), index=True), Column("mode", String(8)),
           Column("pinned", Boolean), Column("created_at", String(32)))

# ---------------------------------------------------------------- 二网平衡（docs/二网平衡设计.md 第 5 节）
balance_units = Table(
    "balance_units", metadata,
    Column("unit_id", String(32), primary_key=True), Column("station_id", String(16), nullable=False, index=True),
    Column("building_id", String(24), nullable=False), Column("unit_no", Integer), Column("name", String(64)),
    Column("area_m2", Float), Column("households", Integer), Column("meter_id", String(40)), Column("valve_id", String(40)),
    Column("participate", Boolean, nullable=False), Column("offset_c", Float, nullable=False),
    Column("valve_pct", Float, nullable=False), Column("updated_at", DateTime), Column("updated_by", String(32)))
balance_settings = Table(
    "balance_settings", metadata,
    Column("station_id", String(16), primary_key=True), Column("interval_min", Integer), Column("observe_h", Float),
    Column("std_target_c", Float), Column("deadband_c", Float), Column("gain_pct_per_c", Float),
    Column("max_step_pct", Float), Column("min_open_pct", Float), Column("stable_cycles", Integer),
    Column("mode", String(12)), Column("updated_at", DateTime), Column("updated_by", String(32)))
balance_runs = _doc("balance_runs", "run_id", Column("station_id", String(16)), Column("status", String(12)),
                    Column("started_at", String(32)), Column("ended_at", String(32)), Column("elapsed_min", Integer),
                    Column("cycle_no", Integer), Column("worst_unit_id", String(32)),
                    indexes=[("station_id",), ("status",)])
balance_samples = Table(
    "balance_samples", metadata,
    Column("run_id", String(32), primary_key=True), Column("t_min", Integer, primary_key=True),
    Column("unit_id", String(32), primary_key=True), Column("station_id", String(16)), Column("ts", DateTime, index=True),
    Column("tg_c", Float), Column("tr_c", Float), Column("flow_tph", Float), Column("heat_kw", Float),
    Column("valve_pct", Float), Column("quality", String(10)))
balance_cycles = Table(
    "balance_cycles", metadata,
    Column("run_id", String(32), primary_key=True), Column("cycle_no", Integer, primary_key=True),
    Column("t_min", Integer), Column("ts", DateTime), Column("phase", String(12)), Column("n_valid", Integer),
    Column("n_excluded", Integer), Column("mean_c", Float), Column("std_c", Float), Column("max_dev_c", Float),
    Column("total_flow_tph", Float), Column("ts2_c", Float), Column("tout_c", Float), Column("n_open", Integer),
    Column("n_close", Integer), Column("state", String(10)), Column("note", String(255)))
balance_actions = Table(
    "balance_actions", metadata,
    Column("run_id", String(32), primary_key=True), Column("cycle_no", Integer, primary_key=True),
    Column("unit_id", String(32), primary_key=True), Column("t_min", Integer), Column("tr_c", Float),
    Column("offset_c", Float), Column("dev_c", Float), Column("valve_from", Float), Column("valve_to", Float),
    Column("flow_tph", Float), Column("action", String(10)), Column("reason", String(128)), Column("status", String(10)))
balance_snapshots = Table(
    "balance_snapshots", metadata,
    Column("snapshot_id", String(32), primary_key=True), Column("station_id", String(16), nullable=False, index=True),
    Column("run_id", String(32)), Column("created_at", String(32)), Column("created_by", String(32)),
    Column("total_flow_tph", Float), Column("open_flow_tph", Float), Column("ts2_c", Float), Column("tout_c", Float),
    Column("pump_freq", Float), Column("std_c", Float), Column("worst_unit_id", String(32)),
    Column("interval_min", Integer), Column("note", String(128)))
balance_snapshot_units = Table(
    "balance_snapshot_units", metadata,
    Column("snapshot_id", String(32), primary_key=True), Column("unit_id", String(32), primary_key=True),
    Column("valve_pct", Float), Column("flow_tph", Float), Column("tr_c", Float), Column("offset_c", Float),
    Column("participate", Boolean))

balance_room_surveys = Table(
    "balance_room_surveys", metadata,
    Column("survey_id", String(32), primary_key=True), Column("station_id", String(16), nullable=False, index=True),
    Column("created_at", String(32)), Column("created_by", String(32)), Column("ts2_c", Float), Column("tout_c", Float),
    Column("run_id", String(32)), Column("elapsed_min", Integer), Column("run_status", String(12)),
    Column("stable_min", Integer), Column("source", String(12)), Column("note", String(128)))
balance_room_units = Table(           # 抽样时刻各单元工况
    "balance_room_units", metadata,
    Column("survey_id", String(32), primary_key=True), Column("unit_id", String(32), primary_key=True),
    Column("tg_c", Float), Column("tr_c", Float), Column("valve_pct", Float), Column("offset_c", Float),
    Column("participate", Boolean), Column("quality", String(64)))
balance_room_readings = Table(
    "balance_room_readings", metadata,
    Column("survey_id", String(32), primary_key=True), Column("unit_id", String(32), primary_key=True),
    Column("household", String(16), primary_key=True), Column("room_c", Float))
balance_unit_signatures = Table(      # 单元热特征 r = UA/L，换天气时据此换算偏移
    "balance_unit_signatures", metadata,
    Column("unit_id", String(32), primary_key=True), Column("station_id", String(16), nullable=False, index=True),
    Column("r", Float), Column("n_households", Integer), Column("survey_id", String(32)), Column("updated_at", DateTime))

DOC_TABLES = {t.name: t for t in (agent_tokens, drafts, commands, gateway_commands, workorders, handoffs,
                                  service_requests, notices, reports, viz, balance_runs)}


def utcnow() -> datetime:
    """不带时区的 UTC 时间（数据库中审计类时间戳统一用 UTC；业务时间用 Asia/Shanghai 本地时间字符串）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def default_url() -> str:
    url = os.environ.get("HEATNET_DB_URL")
    if url:
        return url
    data_dir = Path(os.environ.get("HEATNET_DATA_DIR") or Path(__file__).resolve().parents[1] / "data")
    data_dir.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{data_dir / 'heatnet.db'}"


def _jsonable(o: Any):
    """把记录里的 numpy 数值、datetime 等转成 JSON 可存的原生类型。"""
    return json.loads(json.dumps(o, ensure_ascii=False, default=_default))


def _default(o):
    import numpy as np
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating,)):
        return None if np.isnan(o) else float(o)
    if isinstance(o, (np.bool_,)):
        return bool(o)
    if isinstance(o, (datetime, pd.Timestamp)):
        return o.isoformat()
    if isinstance(o, (set, frozenset, tuple)):
        return list(o)
    return str(o)


class Database:
    def __init__(self, url: str | None = None):
        self.url = url or default_url()
        kw: dict = {"future": True, "pool_pre_ping": True}
        if self.url.startswith("sqlite"):
            kw["connect_args"] = {"check_same_thread": False, "timeout": 30}
        self.engine: Engine = create_engine(self.url, **kw)
        if self.dialect == "sqlite":
            @event.listens_for(self.engine, "connect")
            def _pragma(dbapi_conn, _):          # WAL：读写并发更好；NORMAL 同步在 WAL 下足够安全
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA synchronous=NORMAL")
                cur.execute("PRAGMA foreign_keys=ON")
                cur.close()
        self.lock = threading.RLock()            # SQLite 单写者；PostgreSQL 下也用于保证同一进程内写入有序
        metadata.create_all(self.engine)
        v = self.get_meta("schema_version")
        if v is None:
            self.set_meta("schema_version", SCHEMA_VERSION)

    @property
    def dialect(self) -> str:
        return self.engine.dialect.name

    def describe(self) -> str:
        u = self.engine.url
        return f"{u.get_backend_name()}://{u.host or ''}{'/' + u.database if u.database else ''}".replace("///", "/")

    # ---------- 通用 ----------
    def upsert(self, table: Table, rows: dict | list[dict], conflict: list[str] | None = None):
        rows = [rows] if isinstance(rows, dict) else rows
        if not rows:
            return
        keys = conflict or [c.name for c in table.primary_key.columns]
        stmt = pg_insert(table) if self.dialect == "postgresql" else sqlite_insert(table)
        upd = {c: stmt.excluded[c] for c in rows[0] if c not in keys}
        stmt = stmt.on_conflict_do_update(index_elements=keys, set_=upd) if upd else stmt.on_conflict_do_nothing(index_elements=keys)
        with self.lock, self.engine.begin() as conn:
            conn.execute(stmt, rows)                  # executemany：不受单条语句参数个数上限限制

    def insert_ignore(self, table: Table, rows: list[dict]) -> int:
        """插入，主键冲突的跳过；返回实际插入行数。"""
        if not rows:
            return 0
        ins = pg_insert(table) if self.dialect == "postgresql" else sqlite_insert(table)
        pk = list(table.primary_key.columns)
        # 用 RETURNING 计数：psycopg 3 对 ON CONFLICT DO NOTHING 的 rowcount 返回 -1，不能据此判断是否插入
        stmt = ins.on_conflict_do_nothing(index_elements=[c.name for c in pk]).returning(*pk)
        n = 0
        with self.lock, self.engine.begin() as conn:
            for r in rows:                            # 逐行执行才能拿到每行是否插入（批次很小：网关上报的批号）
                n += len(conn.execute(stmt, r).fetchall())
        return n

    def rows(self, stmt) -> list[dict]:
        with self.engine.connect() as conn:
            return [dict(r._mapping) for r in conn.execute(stmt)]

    def scalar(self, stmt):
        with self.engine.connect() as conn:
            return conn.execute(stmt).scalar()

    def execute(self, stmt):
        with self.lock, self.engine.begin() as conn:
            return conn.execute(stmt)

    def count(self, table: Table) -> int:
        return int(self.scalar(select(func.count()).select_from(table)) or 0)

    # ---------- 文档表 ----------
    def save_doc(self, table: Table, rec: dict, **cols):
        pk = next(iter(table.primary_key.columns)).name
        row = {pk: rec[pk], **{k: v for k, v in cols.items()}, "data": _jsonable(rec), "updated_at": utcnow()}
        self.upsert(table, row)

    def load_docs(self, table: Table, order_by: str | None = None, limit: int | None = None, desc: bool = False) -> list[dict]:
        stmt = select(table.c.data)
        if order_by:
            col = table.c[order_by]
            stmt = stmt.order_by(col.desc() if desc else col)
        if limit:
            stmt = stmt.limit(limit)
        return [r["data"] for r in self.rows(stmt)]

    def delete_doc(self, table: Table, key: str):
        pk = next(iter(table.primary_key.columns))
        self.execute(delete(table).where(pk == key))

    # ---------- 键值 ----------
    def get_meta(self, key: str, default=None):
        rows = self.rows(select(meta_kv.c.value).where(meta_kv.c.key == key))
        return rows[0]["value"] if rows else default

    def set_meta(self, key: str, value):
        self.upsert(meta_kv, {"key": key, "value": _jsonable(value), "updated_at": utcnow()})

    # ---------- 时序 ----------
    def write_frame(self, table: Table, key_col: str, key: str, df: pd.DataFrame, chunk: int = 2000):
        """把逐时 DataFrame 写入宽表（主键冲突时覆盖）。"""
        if df.empty:
            return 0
        cols = [c.name for c in table.columns]
        out = df.reset_index().rename(columns={"index": "ts"})
        out[key_col] = key
        out = out[[c for c in cols if c in out.columns]]
        out = out.astype(object).where(pd.notna(out), None)
        recs = out.to_dict("records")
        for r in recs:
            r["ts"] = pd.Timestamp(r["ts"]).to_pydatetime()
            if "valve_sat" in r and r["valve_sat"] is not None:
                r["valve_sat"] = bool(r["valve_sat"])
        for i in range(0, len(recs), chunk):
            self.upsert(table, recs[i:i + chunk])
        return len(recs)

    def read_frame(self, table: Table, key_col: str, key: str) -> pd.DataFrame:
        with self.engine.connect() as conn:
            df = pd.read_sql(select(table).where(table.c[key_col] == key).order_by(table.c.ts), conn)
        df = df.drop(columns=[key_col]).set_index("ts")
        df.index = pd.DatetimeIndex(pd.to_datetime(df.index), name="ts")
        for c in df.columns:
            if c not in ("season", "valve_sat"):
                df[c] = df[c].astype(float)
        if "valve_sat" in df.columns:
            df["valve_sat"] = df["valve_sat"].fillna(False).astype(bool)
        return df

    def latest_ts(self, table: Table) -> datetime | None:
        return self.scalar(select(func.max(table.c.ts)))

    def prune_raw(self, before: datetime) -> int:
        return self.execute(delete(ts_raw).where(ts_raw.c.ts < before)).rowcount or 0

    def ping(self) -> bool:
        with self.engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True


def sync_assets(db: "Database"):
    """把配置中的热源、热力站、设备写入台账表（启动时同步；台账以配置为准，便于 SQL 查询和资产工具使用）。"""
    from .config import SOURCES, STATIONS
    db.upsert(asset_sources, [{"source_id": s.id, "name": s.name, "kind": s.kind, "capacity_mw": s.capacity_mw,
                               "p_supply": s.p_supply, "p_return": s.p_return, "pump_kw": s.pump_kw,
                               "x": s.xy[0], "y": s.xy[1], "data": _jsonable({"curve": s.curve})} for s in SOURCES])
    db.upsert(asset_stations, [{"station_id": s.id, "source_id": s.source_id, "name": s.name, "area_m2": s.area,
                                "design_index": s.design_index, "system": s.system, "autonomy": s.autonomy,
                                "address": s.address, "x": s.xy[0], "y": s.xy[1],
                                "data": _jsonable({k: getattr(s, k) for k in ("dp_drop", "building_factor", "offset_last",
                                                                              "offset_now", "pump_kw", "pump_freq",
                                                                              "makeup_base")})} for s in STATIONS])
    eq = [{"equip_id": f"{s.id}.{u['id']}", "object_id": s.id, "type": u["type"], "name": u["name"],
           "cap_mw": u.get("cap_mw"), "data": _jsonable(u)} for s in SOURCES for u in s.units]
    for st in STATIONS:
        eq += [{"equip_id": f"{st.id}.HX1", "object_id": st.id, "type": "hx", "name": "板式换热器", "cap_mw": None,
                "data": {}},
               {"equip_id": f"{st.id}.V1", "object_id": st.id, "type": "valve", "name": "一次侧电动调节阀", "cap_mw": None,
                "data": {}},
               {"equip_id": f"{st.id}.P1", "object_id": st.id, "type": "pump", "name": "1#循环泵", "cap_mw": None,
                "data": {"rated_kw": st.pump_kw}},
               {"equip_id": f"{st.id}.P2", "object_id": st.id, "type": "pump", "name": "2#循环泵（备）", "cap_mw": None,
                "data": {"rated_kw": st.pump_kw}},
               {"equip_id": f"{st.id}.MP1", "object_id": st.id, "type": "makeup_pump", "name": "补水泵", "cap_mw": None,
                "data": {}},
               {"equip_id": f"{st.id}.HM1", "object_id": st.id, "type": "heat_meter", "name": "热量表", "cap_mw": None,
                "data": {}}]
    db.upsert(asset_equipment, eq)

