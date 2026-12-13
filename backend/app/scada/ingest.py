"""平台接收端（对接指南第 4 节）：实时数据、历史补传、设备事件、心跳、指令回调、点表、待执行指令。

每个网关只能写入点表中归它负责的点位；可以上报标准点位名（tag），也可以上报现场位号（field_tag），
后者按点表的 scale / offset 换算。同一网关同一 seq 重复上报只处理一次。原始采样写入 ts_raw（默认保留 7 天）。
"""
from __future__ import annotations

import os
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta

import pandas as pd
from sqlalchemy import select, update

from ..config import STATION_BY_ID
from ..sim.history import now_local
from .model import seed_gateways, seed_points

QUALITIES = ("good", "uncertain", "bad", "stale")
MAX_POINTS = 5000
RAW_RETENTION_DAYS = float(os.environ.get("HEATNET_RAW_RETENTION_DAYS", 7))
# 历史补传（小时分辨率）可写入宽表的指标；q1_mw 同时作为 heat_mw，增量类指标为小时增量
HOURLY_STATION = {"ts1", "tr1", "p1s", "p1r", "g1", "ts2", "tr2", "p2s", "p2r", "g2", "ts2_set", "valve", "tin",
                  "pump_freq", "q1_mw", "heat_mw", "heat_gj", "elec_kwh", "water_t", "tout"}
HOURLY_SOURCE = {"ts1", "tr1", "g", "p_s", "p_r", "heat_mw", "heat_gj", "elec_kwh", "water_t", "gas_nm3", "steam_t",
                 "tank_soc", "cost_yuan", "tout"}


class IngestError(ValueError):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def _parse_ts(s: str) -> datetime:
    """接收带时区的 ISO 8601，统一转成平台本地时间（Asia/Shanghai，无时区）。"""
    from ..sim.history import TZ
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        raise IngestError("BAD_TS", f"时间格式无效：{s}（应为 ISO 8601，带时区）") from None
    if dt.tzinfo is not None:
        dt = dt.astimezone(TZ).replace(tzinfo=None)
    return dt


class IngestService:
    def __init__(self, db, engine, dispatcher, store):
        self.db, self.engine, self.dispatcher, self.store = db, engine, dispatcher, store
        self.lock = threading.RLock()
        from ..db import gateways, points
        if not db.count(points):
            db.upsert(points, [{**p, "updated_at": now_local()} for p in seed_points()])
        if not db.count(gateways):
            db.upsert(gateways, [{**g, "created_at": now_local()} for g in seed_gateways()])
        self.reload_points()
        self.gateways = {g["gateway_id"]: g for g in db.rows(gateways.select())}
        for g in self.gateways.values():
            if g.get("push_url"):
                self.dispatcher.push_urls[g["gateway_id"]] = g["push_url"]
        self.stats: dict[str, dict] = defaultdict(lambda: {"batches": 0, "points": 0, "rejected": 0, "last_batch": None,
                                                           "duplicates": 0})
        self._last_prune = 0.0

    # ---------- 点表 ----------
    def reload_points(self):
        from ..db import points
        rows = self.db.rows(points.select())
        self.points = {r["tag"]: r for r in rows}
        self.by_field = {(r["gateway_id"], r["field_tag"]): r for r in rows if r["field_tag"]}
        self.version = int(self.db.get_meta("point_map_version") or 1)

    def bump_version(self):
        self.version += 1
        self.db.set_meta("point_map_version", self.version)

    def point_map(self, gateway_id: str) -> dict:
        pts = [{k: p[k] for k in ("tag", "field_tag", "description", "unit", "scale", "offset", "range_lo", "range_hi",
                                  "rw", "readback", "period_s")} for p in self.points.values() if p["gateway_id"] == gateway_id]
        return {"gateway_id": gateway_id, "version": self.version, "points": sorted(pts, key=lambda p: p["tag"]),
                "public_key": self.dispatcher.signer.public_pem(), "server_time": now_local().isoformat(timespec="seconds")}

    def _gateway(self, gateway_id: str, principal_id: str) -> dict:
        if gateway_id != principal_id:
            raise IngestError("GATEWAY_MISMATCH", f"令牌属于 {principal_id}，不能以 {gateway_id} 的身份上报", 403)
        g = self.gateways.get(gateway_id)
        if not g:
            raise IngestError("UNKNOWN_GATEWAY", f"网关 {gateway_id} 未登记", 404)
        return g

    def _resolve(self, gateway_id: str, tag: str) -> tuple[dict | None, bool]:
        p = self.points.get(tag)
        if p is not None:
            return p, False
        p = self.by_field.get((gateway_id, tag))
        return p, p is not None

    def _seq_seen(self, gateway_id: str, seq, kind: str) -> bool:
        if seq is None:
            return False
        from ..db import ingest_batches
        n = self.db.insert_ignore(ingest_batches, [{"gateway_id": gateway_id, "seq": int(seq), "kind": kind,
                                                    "received_at": now_local(), "accepted": 0}])
        return n == 0

    # ---------- 4.1 实时 ----------
    def realtime(self, principal_id: str, body: dict) -> dict:
        gid = str(body.get("gateway_id") or "")
        self._gateway(gid, principal_id)
        pts = body.get("points") or []
        if not isinstance(pts, list) or len(pts) > MAX_POINTS:
            raise IngestError("BAD_BATCH", f"points 须为数组，每批不超过 {MAX_POINTS} 个点")
        st = self.stats[gid]
        if self._seq_seen(gid, body.get("seq"), "realtime"):
            st["duplicates"] += 1
            return {"accepted": 0, "rejected": [], "duplicate": True, "server_time": now_local().isoformat(timespec="milliseconds")}
        accepted, rejected, raw = 0, [], []
        for x in pts:
            tag = str(x.get("tag", ""))
            p, by_field = self._resolve(gid, tag)
            if p is None:
                rejected.append({"tag": tag, "reason": "未知点位"})
                continue
            if p["gateway_id"] != gid:
                rejected.append({"tag": tag, "reason": "不属于该网关负责的对象"})
                continue
            q = x.get("quality", "good")
            if q not in QUALITIES:
                rejected.append({"tag": tag, "reason": f"quality 须为 {QUALITIES}"})
                continue
            try:
                ts = _parse_ts(x.get("ts") or body.get("sent_at") or now_local().isoformat())
            except IngestError as e:
                rejected.append({"tag": tag, "reason": e.message})
                continue
            v = x.get("value")
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                v = float(v)
                if by_field:
                    v = v * (p["scale"] or 1.0) + (p["offset"] or 0.0)
                lo, hi = p["range_lo"], p["range_hi"]
                if q == "good" and lo is not None and hi is not None and not lo <= v <= hi:
                    q = "uncertain"                       # 超量程：保留数值，降为可疑
            elif isinstance(v, bool):
                v = float(v)
            self.engine.ingest(p["tag"], v, ts.isoformat(timespec="seconds"), q)
            raw.append({"tag": p["tag"], "ts": ts, "value": v if isinstance(v, float) else None,
                        "text_value": None if isinstance(v, float) else str(v)[:64], "quality": q, "gateway_id": gid})
            accepted += 1
        if raw:
            from ..db import ts_raw
            self.db.upsert(ts_raw, raw)
        st["batches"] += 1
        st["points"] += accepted
        st["rejected"] += len(rejected)
        st["last_batch"] = now_local().isoformat(timespec="seconds")
        self._maybe_prune()
        return {"accepted": accepted, "rejected": rejected[:100], "duplicate": False,
                "server_time": now_local().isoformat(timespec="milliseconds")}

    def _maybe_prune(self):
        if time.time() - self._last_prune > 3600:
            self._last_prune = time.time()
            self.db.prune_raw(now_local() - timedelta(days=RAW_RETENTION_DAYS))

    # ---------- 4.2 历史补传 ----------
    def history(self, principal_id: str, body: dict) -> dict:
        gid = str(body.get("gateway_id") or "")
        self._gateway(gid, principal_id)
        res = body.get("resolution", "raw")
        if res not in ("raw", "hour"):
            raise IngestError("BAD_RESOLUTION", "resolution 须为 raw 或 hour")
        if self._seq_seen(gid, body.get("seq"), "history"):
            return {"accepted": 0, "rejected": [], "duplicate": True}
        accepted, rejected = 0, []
        raw, hourly = [], defaultdict(dict)              # (object_id, ts) -> {metric: value}
        for x in body.get("points") or []:
            tag = str(x.get("tag", ""))
            p, by_field = self._resolve(gid, tag)
            if p is None or p["gateway_id"] != gid:
                rejected.append({"tag": tag, "reason": "未知点位或不属于该网关"})
                continue
            for item in x.get("values") or []:
                try:
                    ts, v, q = _parse_ts(item[0]), item[1], (item[2] if len(item) > 2 else "good")
                except (IngestError, IndexError, TypeError):
                    rejected.append({"tag": tag, "reason": "values 每项须为 [时间, 值, 质量]"})
                    break
                if isinstance(v, (int, float)) and by_field:
                    v = float(v) * (p["scale"] or 1.0) + (p["offset"] or 0.0)
                if res == "raw":
                    raw.append({"tag": p["tag"], "ts": ts, "value": float(v) if isinstance(v, (int, float)) else None,
                                "text_value": None if isinstance(v, (int, float)) else str(v)[:64], "quality": q,
                                "gateway_id": gid})
                elif q in ("good", "uncertain") and isinstance(v, (int, float)):
                    hourly[(p["object_id"], ts.replace(minute=0, second=0, microsecond=0))][p["metric"]] = float(v)
                accepted += 1
        if raw:
            from ..db import ts_raw
            for i in range(0, len(raw), 2000):
                self.db.upsert(ts_raw, raw[i:i + 2000])
        hours = self._write_hourly(hourly) if hourly else 0
        return {"accepted": accepted, "rejected": rejected[:100], "hours_written": hours, "duplicate": False}

    def _write_hourly(self, hourly: dict) -> int:
        by_obj = defaultdict(list)
        for (oid, ts), vals in hourly.items():
            allowed = HOURLY_STATION if oid in STATION_BY_ID else HOURLY_SOURCE
            row = {k: v for k, v in vals.items() if k in allowed}
            if "q1_mw" in row and "heat_mw" not in row:
                row["heat_mw"] = row["q1_mw"]
            if "heat_mw" in row and "heat_gj" not in row:
                row["heat_gj"] = row["heat_mw"] * 3.6
            row.pop("q1_mw", None) if oid not in STATION_BY_ID else None
            by_obj[oid].append((ts, row))
        n = 0
        for oid, items in by_obj.items():
            if oid == "NET":
                continue
            df = pd.DataFrame([r for _, r in items], index=pd.DatetimeIndex([t for t, _ in items], name="ts")).sort_index()
            df["season"] = "this"
            self.store.upsert_hours(oid, df)
            n += len(df)
        return n

    # ---------- 4.3 设备事件 ----------
    def events(self, principal_id: str, body: dict, audit) -> dict:
        gid = str(body.get("gateway_id") or "")
        self._gateway(gid, principal_id)
        n, rejected = 0, []
        for ev in body.get("events") or []:
            oid = str(ev.get("object_id", ""))
            if oid not in STATION_BY_ID and oid not in {s for s in self.gateways[gid]["sources"]}:
                rejected.append({"event_id": ev.get("event_id"), "reason": "对象不存在"})
                continue
            src = STATION_BY_ID[oid].source_id if oid in STATION_BY_ID else oid
            if src not in self.gateways[gid]["sources"]:
                rejected.append({"event_id": ev.get("event_id"), "reason": "不属于该网关负责的对象"})
                continue
            if not ev.get("code") or ev.get("state", "raise") not in ("raise", "clear"):
                rejected.append({"event_id": ev.get("event_id"), "reason": "code 必填，state 须为 raise / clear"})
                continue
            self.engine.device_event(ev)
            audit("device_event", f"采集网关 {gid}", oid, {k: ev.get(k) for k in ("event_id", "code", "level", "message",
                                                                                 "state", "ts")}, ev.get("state", "raise"))
            n += 1
        return {"accepted": n, "rejected": rejected}

    # ---------- 4.4 心跳 ----------
    def heartbeat(self, principal_id: str, body: dict) -> dict:
        gid = str(body.get("gateway_id") or "")
        g = self._gateway(gid, principal_id)
        now = time.time()
        self.engine.gw_seen[gid] = now
        links = []
        for ln in body.get("links") or []:
            oid = str(ln.get("object_id", ""))
            if oid in STATION_BY_ID and STATION_BY_ID[oid].source_id in g["sources"] or oid in g["sources"]:
                self.engine.links[oid] = {"online": bool(ln.get("online", True)), "remote": ln.get("remote"),
                                          "last_seen": ln.get("last_seen"), "gateway_id": gid, "rx": now}
                links.append(ln)
        from ..db import gateways
        data = {**(g.get("data") or {}), "links": links, "queue": body.get("queue"), "ts": body.get("ts")}
        g.update({"status": "online", "last_heartbeat": now_local(), "version": str(body.get("version") or "")[:32],
                  "data": data})
        self.db.execute(update(gateways).where(gateways.c.gateway_id == gid).values(
            status="online", last_heartbeat=g["last_heartbeat"], version=g["version"], data=data))
        return {"server_time": now_local().isoformat(timespec="milliseconds"), "point_map_version": self.version}

    # ---------- 管理视图 ----------
    def gateway_status(self) -> list[dict]:
        out = []
        now = time.time()
        # 仿真模式下引擎没有采集缓存：网关一律离线、点位无新值（不能报错，接入管理页在两种模式下都要能打开）
        gw_seen = getattr(self.engine, "gw_seen", {})
        latest = getattr(self.engine, "latest", {})
        for gid, g in sorted(self.gateways.items()):
            seen = gw_seen.get(gid)
            pts = [p for p in self.points.values() if p["gateway_id"] == gid]
            fresh = sum(1 for p in pts if (x := latest.get(p["tag"])) and now - x["rx"] < 60)
            good = sum(1 for p in pts if (x := latest.get(p["tag"])) and now - x["rx"] < 60 and x["q"] == "good")
            st = self.stats.get(gid, {})
            out.append({"gateway_id": gid, "name": g["name"], "sources": g["sources"], "push_url": g.get("push_url"),
                        "online": bool(seen and now - seen < 35), "last_heartbeat": g.get("last_heartbeat"),
                        "version": g.get("version"), "points": len(pts), "fresh_points": fresh,
                        "completeness": round(good / len(pts) * 100, 1) if pts else None,
                        "links": (g.get("data") or {}).get("links", []), "stats": dict(st),
                        "commands_pending": len(self.dispatcher.pending(gid))})
        return out

    def set_push_url(self, gateway_id: str, url: str | None):
        from ..db import gateways
        if gateway_id not in self.gateways:
            raise IngestError("UNKNOWN_GATEWAY", f"网关 {gateway_id} 未登记", 404)
        url = (url or "").strip() or None
        if url and not url.startswith(("http://", "https://")):
            raise IngestError("BAD_URL", "push_url 须以 http:// 或 https:// 开头")
        self.gateways[gateway_id]["push_url"] = url
        self.db.execute(update(gateways).where(gateways.c.gateway_id == gateway_id).values(push_url=url))
        if url:
            self.dispatcher.push_urls[gateway_id] = url
        else:
            self.dispatcher.push_urls.pop(gateway_id, None)

    def update_point(self, tag: str, fields: dict) -> dict:
        from ..db import points
        if tag not in self.points:
            raise IngestError("NOT_FOUND", f"点位 {tag} 不存在", 404)
        allowed = {k: v for k, v in fields.items() if k in ("field_tag", "scale", "offset", "range_lo", "range_hi",
                                                            "period_s", "description", "confirmed")}
        if not allowed:
            raise IngestError("BAD_FIELDS", "可修改字段：field_tag、scale、offset、range_lo、range_hi、period_s、description、confirmed")
        self.db.execute(update(points).where(points.c.tag == tag).values(**allowed, updated_at=now_local()))
        self.reload_points()
        self.bump_version()
        return self.points[tag]

    def raw_series(self, tag: str, minutes: int = 60) -> list[dict]:
        from ..db import ts_raw
        since = now_local() - timedelta(minutes=minutes)
        rows = self.db.rows(select(ts_raw).where(ts_raw.c.tag == tag, ts_raw.c.ts >= since).order_by(ts_raw.c.ts))
        return [{"ts": r["ts"].isoformat(timespec="seconds"), "value": r["value"], "text": r["text_value"],
                 "quality": r["quality"]} for r in rows]
