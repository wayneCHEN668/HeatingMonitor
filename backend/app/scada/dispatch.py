"""控制指令经采集网关下发（对接指南第 5.1、6 节）。

链路：调控审批令牌校验通过 → GatewayActuator.precheck（在线、远程状态）→ Dispatcher.issue 生成带 Ed25519 签名的
网关指令 → 网关拉取（GET /api/ingest/commands/pending）或平台推送（POST {push_url}/commands）→ 网关回调
accepted / written / confirmed（附回读值）/ rejected / failed → 平台核对回读值与设定一致才判为成功。

状态：issued → accepted → written → confirmed（成功）；rejected / failed（网关或控制器拒绝）；
      expired（有效期内没有网关接收）；timeout（已接收但规定时间内没有确认，标为“未确认”，不自动重发）。
签名私钥保存在数据目录 command_signing.key（权限 600，生产环境应放在 KMS / 独立安全网关）。
"""
from __future__ import annotations

import base64
import json
import os
import secrets
import threading
import time
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Callable

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from ..sim.history import now_local
from .model import OVERRIDE_TO_METRIC

TERMINAL = {"confirmed", "rejected", "failed", "expired", "timeout"}
GATEWAY_STATUSES = {"accepted", "written", "confirmed", "rejected", "failed"}
ORDER = {"issued": 0, "push_failed": 0, "accepted": 1, "written": 2, "confirmed": 3, "rejected": 3, "failed": 3,
         "expired": 3, "timeout": 3}


def canonical(payload: dict) -> bytes:
    """签名原文：除 signature 外的字段，按键排序的紧凑 JSON（网关按同样规则验签）。"""
    body = {k: v for k, v in payload.items() if k != "signature"}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


class CommandSigner:
    def __init__(self, data_dir: str | os.PathLike | None):
        key = None
        if data_dir is not None:
            p = Path(data_dir) / "command_signing.key"
            if p.exists():
                key = serialization.load_pem_private_key(p.read_bytes(), password=None)
            else:
                key = Ed25519PrivateKey.generate()
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                serialization.NoEncryption()))
                p.chmod(0o600)
        self.key: Ed25519PrivateKey = key or Ed25519PrivateKey.generate()

    def public_pem(self) -> str:
        return self.key.public_key().public_bytes(serialization.Encoding.PEM,
                                                  serialization.PublicFormat.SubjectPublicKeyInfo).decode()

    def sign(self, payload: dict) -> str:
        return base64.b64encode(self.key.sign(canonical(payload))).decode()


def verify_signature(public_pem: str, payload: dict) -> bool:
    try:
        pub = serialization.load_pem_public_key(public_pem.encode())
        assert isinstance(pub, Ed25519PublicKey)
        pub.verify(base64.b64decode(payload.get("signature", "")), canonical(payload))
        return True
    except (InvalidSignature, ValueError, AssertionError, TypeError):
        return False


def values_match(written, readback, tol: float = 0.05) -> bool:
    if isinstance(written, (list, tuple)):
        return isinstance(readback, (list, tuple)) and len(written) == len(readback) and \
            all(values_match(a, b, tol) for a, b in zip(written, readback))
    if isinstance(written, (int, float)) and not isinstance(written, bool):
        try:
            return abs(float(readback) - float(written)) <= max(tol, abs(float(written)) * 0.005)
        except (TypeError, ValueError):
            return False
    return written == readback


class Dispatcher:
    def __init__(self, db, signer: CommandSigner, ttl_s: int | None = None, confirm_timeout_s: int | None = None,
                 http_factory: Callable | None = None):
        self.db, self.signer = db, signer
        self.ttl_s = int(ttl_s or os.environ.get("HEATNET_CMD_TTL", 60))
        self.confirm_timeout_s = int(confirm_timeout_s or os.environ.get("HEATNET_CMD_CONFIRM_TIMEOUT", 60))
        self.http_factory = http_factory          # 推送模式使用的 HTTP 客户端工厂（测试可注入）
        self.lock = threading.RLock()
        self.cmds: dict[str, dict] = {}
        self.on_result: list[Callable[[dict], None]] = []
        self.push_urls: dict[str, str] = {}      # gateway_id -> push_url（由网关管理维护）
        if db is not None:
            from ..db import gateway_commands
            self.cmds = {c["command_id"]: c for c in db.load_docs(gateway_commands, order_by="issued_at")}

    def _save(self, c: dict):
        if self.db is not None:
            from ..db import gateway_commands
            self.db.save_doc(gateway_commands, c, gateway_id=c["gateway_id"], station_id=c["station_id"],
                             status=c["status"], issued_at=c["issued_at"], expires_at=c["expires_at"])

    def _set(self, c: dict, status: str, reason: str = "", readback: dict | None = None, by: str = "平台"):
        c["status"] = status
        if reason:
            c["reason"] = reason
        if readback is not None:
            c["readback"] = readback
        c["history"].append({"ts": now_local().isoformat(timespec="seconds"), "status": status, "by": by,
                             **({"reason": reason} if reason else {})})
        c[f"{status}_epoch"] = time.time()
        self._save(c)
        for cb in self.on_result:
            cb(c)

    # ---------- 下发 ----------
    def issue(self, *, gateway_id: str, station_id: str, writes: list[dict], previous: list[dict], approver: str,
              executed_by: str, control_command_id: str, kind: str) -> dict:
        now = now_local()
        payload = {
            "command_id": ("GC" if kind == "execute" else "GR") + uuid.uuid4().hex[:10].upper(),
            "station_id": station_id, "writes": writes, "previous": previous,
            "issued_at": now.isoformat(timespec="seconds"),
            "expires_at": (now + timedelta(seconds=self.ttl_s)).isoformat(timespec="seconds"),
            "approver": approver, "executed_by": executed_by, "nonce": secrets.token_hex(8),
        }
        payload["signature"] = self.signer.sign(payload)
        rec = {**payload, "gateway_id": gateway_id, "status": "issued", "kind": kind,
               "control_command_id": control_command_id, "issued_epoch": time.time(),
               "history": [{"ts": payload["issued_at"], "status": "issued", "by": "平台"}]}
        with self.lock:
            self.cmds[rec["command_id"]] = rec
            self._save(rec)
        url = self.push_urls.get(gateway_id)
        if url:
            threading.Thread(target=self._push, args=(rec, url), daemon=True).start()
        return rec

    @staticmethod
    def payload_of(rec: dict) -> dict:
        return {k: rec[k] for k in ("command_id", "station_id", "writes", "previous", "issued_at", "expires_at",
                                    "approver", "executed_by", "nonce", "signature")}

    def _push(self, rec: dict, url: str):
        """推送模式：POST {push_url}/commands；失败时保留为待拉取，网关仍可通过拉取接口取到。"""
        try:
            import httpx
            client = self.http_factory() if self.http_factory else httpx.Client(timeout=5)
            r = client.post(url.rstrip("/") + "/commands", json=self.payload_of(rec))
            if r.status_code in (200, 202):
                with self.lock:
                    if rec["status"] == "issued":
                        self._set(rec, "accepted", by=f"网关 {rec['gateway_id']}（推送）")
            else:
                body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
                with self.lock:
                    self._set(rec, "rejected", reason=f"{r.status_code} {body.get('code', '')} {body.get('message', '')}".strip(),
                              by=f"网关 {rec['gateway_id']}（推送）")
        except Exception as e:  # noqa: BLE001
            with self.lock:
                if rec["status"] == "issued":
                    rec["status"] = "push_failed"
                    rec["history"].append({"ts": now_local().isoformat(timespec="seconds"), "status": "push_failed",
                                           "by": "平台", "reason": str(e)[:120]})
                    self._save(rec)

    def pending(self, gateway_id: str) -> list[dict]:
        now = now_local().isoformat(timespec="seconds")
        with self.lock:
            return [self.payload_of(c) for c in self.cmds.values() if c["gateway_id"] == gateway_id
                    and c["status"] in ("issued", "push_failed") and c["expires_at"] >= now]

    # ---------- 回调 ----------
    def result(self, gateway_id: str, command_id: str, status: str, readback: dict | None, reason: str = "") -> dict:
        from .ingest import IngestError
        if status not in GATEWAY_STATUSES:
            raise IngestError("BAD_STATUS", f"status 须为 {sorted(GATEWAY_STATUSES)}")
        with self.lock:
            c = self.cmds.get(command_id)
            if not c or c["gateway_id"] != gateway_id:
                raise IngestError("NOT_FOUND", f"指令 {command_id} 不存在或不属于该网关")
            if c["status"] in TERMINAL:
                return c                                   # 终态后的重复回调忽略（幂等）
            if ORDER[status] <= ORDER[c["status"]] and status != "confirmed":
                return c                                   # 重复或乱序到达的旧状态忽略
            by = f"网关 {gateway_id}"
            if status == "confirmed":
                rb = readback or {}
                bad = [w["tag"] for w in c["writes"] if not values_match(w["value"], rb.get(w["tag"]))]
                if bad:
                    self._set(c, "failed", reason=f"回读值与设定不一致：{'、'.join(bad)}", readback=rb, by=by)
                    return c
                self._set(c, "confirmed", readback=rb, by=by)
            else:
                self._set(c, status, reason=reason, readback=readback, by=by)
            return c

    def check_timeouts(self):
        now_iso = now_local().isoformat(timespec="seconds")
        t = time.time()
        with self.lock:
            for c in list(self.cmds.values()):
                if c["status"] in ("issued", "push_failed") and c["expires_at"] < now_iso:
                    self._set(c, "expired", reason="有效期内没有网关接收指令")
                elif c["status"] in ("accepted", "written") and t - c["issued_epoch"] > self.confirm_timeout_s:
                    self._set(c, "timeout", reason=f"{self.confirm_timeout_s} 秒内未收到回读确认，状态未知，请人工核实（不会自动重发）")

    def list(self, gateway_id: str | None = None, limit: int = 200) -> list[dict]:
        rows = sorted((c for c in self.cmds.values() if gateway_id in (None, c["gateway_id"])),
                      key=lambda c: c["issued_at"], reverse=True)
        return rows[:limit]


class GatewayActuator:
    """SCADA 模式下 ControlService 的执行器：把草案参数转换成网关写入点并下发。"""

    def __init__(self, dispatcher: Dispatcher, engine, gateway_for: Callable[[str], str]):
        self.dispatcher, self.engine, self.gateway_for = dispatcher, engine, gateway_for

    def precheck(self, station_id: str):
        from ..services.control import ControlError
        r = self.engine.snapshot["stations"].get(station_id, {})
        if not r.get("online"):
            raise ControlError("DEVICE_OFFLINE", "站点通讯中断，不能下发（现场保持当前设定）")
        if r.get("remote") is False:
            raise ControlError("LOCAL_MODE", "站点处于就地控制，平台不能下发；请现场切换为远程后再试")

    @staticmethod
    def writes_of(station_id: str, override: dict) -> list[dict]:
        out = []
        for k, v in override.items():
            m = OVERRIDE_TO_METRIC.get(k)
            if m is None or v is None:
                continue
            val = [[float(a), float(b)] for a, b in v] if k == "curve" else (v if k == "mode" else round(float(v), 2))
            out.append({"tag": f"{station_id}.{m}", "value": val})
        return out

    def apply(self, station_id: str, override: dict, *, previous: dict, control_command_id: str, kind: str,
              approver: str, executed_by: str) -> dict:
        writes = self.writes_of(station_id, override)
        prev = self.writes_of(station_id, {k: previous.get(k) for k in override})
        rec = self.dispatcher.issue(gateway_id=self.gateway_for(station_id), station_id=station_id, writes=writes,
                                    previous=prev, approver=approver, executed_by=executed_by,
                                    control_command_id=control_command_id, kind=kind)
        return {"status": "dispatching" if kind == "execute" else "rolling_back",
                "ack": {"status": "issued", "gateway_command_id": rec["command_id"], "gateway_id": rec["gateway_id"]}}
