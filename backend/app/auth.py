"""身份认证、角色权限（RBAC）、数据范围与智能体委托授权。

对应设计文档第十一节“安全护栏”：
- 权限不靠提示词约束，而在服务端强制执行：每个接口声明所需权限；
- 智能体权限 = 智能体白名单 ∩ 当前用户权限：用户为智能体签发“委托令牌”，令牌里带智能体档案（dispatch/analyst）；
- 数据范围：按热源片区限定可见对象，实时、历史、统计、AI、调控一律过滤；
- “批准”只接受人工会话：任何智能体档案的白名单里都没有 control:approve，委托令牌永远拿不到这个权限。

用户、委托令牌登记簿、网关令牌登记簿、已注销令牌保存在数据库（app/db.py）；密码用 PBKDF2 加盐存储；
令牌用 HMAC-SHA256 签名。签名密钥取环境变量 HEATNET_SECRET；未设置时在数据目录生成 secret.key（权限 600）
并在重启后沿用，这样重启不会让所有人掉线。

主体（Principal）有三种：human 人工会话、agent 智能体（委托令牌）、gateway 采集网关（只有 ingest:write）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from .config import SOURCES, STATIONS
from .sim.history import now_local
from .db import utcnow

# ---------------------------------------------------------------- 权限与角色
PERMISSIONS: dict[str, str] = {
    "monitor:read": "查看实时监控、工艺图、报警",
    "analytics:read": "查看统计分析",
    "ai:read": "查看 AI 分析与预测",
    "alarm:ack": "确认报警",
    "control:draft": "草拟调控指令、安全校验、提交审批",
    "control:execute": "凭令牌下发指令、回滚",
    "control:approve": "批准或驳回调控请求（签发令牌）",
    "balance:operate": "启停二网平衡、调整参数与单元配置、下发单元阀门",
    "audit:read": "查看审计日志",
    "agent:delegate": "为智能体签发委托令牌",
    "kb:read": "检索知识库（规程、手册、案例）",
    "kb:write": "提交处置案例（待专家审核）",
    "kb:review": "审核处置案例",
    "kb:manage": "上传与删除知识库文档",
    "ops:read": "查看工单、巡检计划、交接班",
    "ops:write": "创建与派发工单、生成巡检计划、接收移交",
    "service:read": "查看客服诉求、用户概况（脱敏）、通知",
    "service:write": "登记诉求、生成回复草稿、移交调度",
    "service:notify": "确认并发送停热/抢修等用户通知",
    "customer:pii": "查看用户完整姓名与电话（记审计）",
    "report:read": "查看已生成的报告",
    "report:write": "生成日报、周报、节能报告与事故报告草稿",
    "report:review": "审核事故报告并填写原因与整改结论",
    "user:manage": "管理用户账号、角色与数据范围",
    "gateway:manage": "管理采集网关、签发网关令牌、维护点表",
    "ingest:write": "上报采集数据、回调指令结果（仅采集网关）",
}
GATEWAY_ONLY = {"ingest:write"}
_ALL = frozenset(PERMISSIONS) - GATEWAY_ONLY
_VIEW = {"monitor:read", "analytics:read", "ai:read", "kb:read"}

ROLES: dict[str, tuple[str, frozenset[str]]] = {
    "admin": ("系统管理员", _ALL),
    "chief": ("值班调度长", frozenset(_VIEW | {"alarm:ack", "control:draft", "control:execute", "control:approve",
                                              "balance:operate", "audit:read", "agent:delegate", "kb:write", "kb:review",
                                              "ops:read", "ops:write", "service:read",
                                              "report:read", "report:write", "report:review"})),
    "dispatcher": ("调度员", frozenset(_VIEW | {"alarm:ack", "control:draft", "control:execute", "balance:operate",
                                            "agent:delegate",
                                            "kb:write", "ops:read", "ops:write", "service:read", "report:read",
                                            "report:write"})),
    "manager": ("经营管理", frozenset(_VIEW | {"agent:delegate", "ops:read", "service:read", "report:read", "report:write"})),
    "stationmaster": ("片区站长", frozenset(_VIEW | {"alarm:ack", "agent:delegate", "kb:write", "ops:read", "ops:write",
                                              "service:read", "report:read", "report:write"})),
    "service": ("客服坐席", frozenset({"monitor:read", "agent:delegate", "kb:read", "ops:read", "ops:write",
                                      "service:read", "service:write", "service:notify", "customer:pii"})),
}

# 智能体档案白名单（设计文档第九节：只有调度智能体可以使用 control_*；任何智能体都不能批准）
AGENT_PROFILES: dict[str, tuple[str, frozenset[str]]] = {
    "dispatch": ("调度智能体", frozenset(_VIEW | {"control:draft", "control:execute", "kb:write", "ops:read",
                                              "service:read", "report:read", "report:write"})),
    # 分析智能体：只读业务数据；可生成报告（R1，只产出报告文档，不改业务数据）
    "analyst": ("分析智能体", frozenset(_VIEW | {"report:read", "report:write"})),
    # 客服智能体：查用户概况（只脱敏）、分类、写回复草稿、建工单、移交调度；通知只能起草，发送须人工确认
    "service": ("客服智能体", frozenset({"monitor:read", "kb:read", "ops:read", "ops:write", "service:read",
                                         "service:write", "service:notify"})),
    # 运维智能体：工单、派单建议、巡检计划、交接班；可沉淀处置案例
    "ops": ("运维智能体", frozenset({"monitor:read", "ai:read", "analytics:read", "kb:read", "kb:write", "ops:read",
                                     "ops:write", "report:read", "report:write"})),
}
# 任何智能体都不能批准调控、不能审核案例、不能管理知识库文档、不能看用户完整个人信息
assert all(not p & {"control:approve", "kb:review", "kb:manage", "customer:pii", "report:review", "audit:read",
                    "user:manage", "gateway:manage", "ingest:write",
                    "balance:operate"} for _, p in AGENT_PROFILES.values())
# 采集网关的写入权限不属于任何人工角色
assert all(not p & GATEWAY_ONLY for _, p in ROLES.values())

SESSION_TTL = 12 * 3600
AGENT_TTL_MAX_DAYS = 90


@dataclass
class User:
    username: str
    name: str
    role: str
    sources: frozenset[str] | None          # None = 全网；否则为可见热源片区
    pw_hash: str
    salt: str
    active: bool = True


# 演示账号（生产环境替换为企业统一身份认证 / LDAP / OAuth）
DEMO_USERS = [
    ("admin", "系统管理员", "admin", None, "admin123"),
    ("chief", "李调度长", "chief", None, "chief123"),
    ("dispatcher", "张调度", "dispatcher", None, "disp123"),
    ("manager", "王经理", "manager", None, "mgr123"),
    ("zhao", "赵站长", "stationmaster", ["HS02"], "zhao123"),
    ("service", "刘客服", "service", None, "svc123"),
]


def _hash_pw(pw: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 60_000).hex()


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


# ---------------------------------------------------------------- 主体
@dataclass(frozen=True)
class Principal:
    username: str
    name: str
    role: str
    kind: str                                # human | agent | gateway
    perms: frozenset[str]
    sources: frozenset[str] | None           # None = 全网
    jti: str
    agent: str | None = None
    profile: str | None = None

    @property
    def role_name(self) -> str:
        return "采集网关" if self.kind == "gateway" else ROLES[self.role][0]

    @property
    def label(self) -> str:
        """写入审计与业务记录的身份。"""
        if self.kind == "agent":
            return f"{self.agent}（代 {self.name}）"
        if self.kind == "gateway":
            return f"采集网关 {self.username}"
        return f"{self.name}（{self.role_name}）"

    @property
    def is_global(self) -> bool:
        return self.sources is None

    @property
    def visible_sources(self) -> list[str]:
        return [s.id for s in SOURCES if self.sources is None or s.id in self.sources]

    @property
    def visible_stations(self) -> list[str]:
        return [s.id for s in STATIONS if self.sources is None or s.source_id in self.sources]

    def can_see(self, oid: str) -> bool:
        return oid == "NET" or oid in self.visible_sources or oid in self.visible_stations

    def has(self, perm: str) -> bool:
        return perm in self.perms

    def public(self) -> dict:
        return {"username": self.username, "name": self.name, "role": self.role, "role_name": self.role_name,
                "kind": self.kind, "agent": self.agent, "profile": self.profile, "label": self.label,
                "permissions": sorted(self.perms),
                "scope": {"global": self.is_global, "sources": self.visible_sources,
                          "stations": self.visible_stations}}


class AuthError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


# ---------------------------------------------------------------- 服务
def _load_secret(data_dir) -> bytes:
    env = os.environ.get("HEATNET_SECRET", "")
    if env:
        return env.encode()
    if data_dir is None:
        return secrets.token_bytes(32)
    from pathlib import Path
    p = Path(data_dir) / "secret.key"
    if p.exists():
        return bytes.fromhex(p.read_text().strip())
    p.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    p.write_text(key.hex())
    p.chmod(0o600)
    return key


class AuthService:
    """db 为 None 时纯内存（单元测试或无库运行）。"""

    def __init__(self, db=None, data_dir=None, demo: bool | None = None):
        self.db = db
        self.secret = _load_secret(data_dir if data_dir is not None else (os.environ.get("HEATNET_DATA_DIR") if db is not None else None))
        self.users: dict[str, User] = {}
        self.agent_tokens: dict[str, dict] = {}       # jti -> 登记（不保存令牌本身）；含 kind=gateway 的网关令牌
        self.revoked: set[str] = set()
        self.login_failures: dict[str, list[float]] = {}
        self._touched: dict[str, float] = {}
        self.demo = (os.environ.get("HEATNET_DEMO", "1") != "0") if demo is None else demo
        self._load()

    # ---------- 持久化 ----------
    def _load(self):
        if self.db is None:
            self._seed_users()
            return
        from .db import agent_tokens, revoked_tokens, users
        rows = self.db.rows(users.select())
        if not rows:
            self._seed_users()
        else:
            for r in rows:
                self.users[r["username"]] = User(r["username"], r["name"], r["role"],
                                                 frozenset(r["sources"]) if r["sources"] else None, r["pw_hash"], r["salt"],
                                                 bool(r["active"]))
        self.agent_tokens = {d["jti"]: d for d in self.db.load_docs(agent_tokens)}
        now = utcnow()
        self.revoked = {r["jti"] for r in self.db.rows(revoked_tokens.select())
                        if not r["expires_at"] or r["expires_at"] > now}
        self.revoked |= {j for j, d in self.agent_tokens.items() if d.get("revoked")}

    def _seed_users(self):
        """库中没有用户时：演示模式写入演示账号；否则只建管理员（密码取 HEATNET_ADMIN_PASSWORD，未设置则随机生成并打印）。"""
        if self.demo:
            seed = DEMO_USERS
        else:
            pw = os.environ.get("HEATNET_ADMIN_PASSWORD") or secrets.token_urlsafe(12)
            if not os.environ.get("HEATNET_ADMIN_PASSWORD"):
                import logging
                logging.getLogger("heatnet").warning("已创建管理员 admin，初始密码：%s（请登录后立即修改）", pw)
            seed = [("admin", "系统管理员", "admin", None, pw)]
        for username, name, role, sources, pw in seed:
            salt = secrets.token_hex(8)
            self.users[username] = User(username, name, role, frozenset(sources) if sources else None, _hash_pw(pw, salt), salt)
            self._save_user(self.users[username])

    def _save_user(self, u: User):
        if self.db is None:
            return
        from .db import users
        now = utcnow()
        self.db.upsert(users, {"username": u.username, "name": u.name, "role": u.role,
                               "sources": sorted(u.sources) if u.sources else None, "pw_hash": u.pw_hash,
                               "salt": u.salt, "active": u.active, "created_at": now, "updated_at": now})

    def _save_token(self, rec: dict):
        if self.db is None:
            return
        from .db import agent_tokens
        self.db.save_doc(agent_tokens, rec, owner=rec["owner"], kind=rec.get("kind", "agent"),
                         revoked=bool(rec.get("revoked")), expires_at=datetime.fromisoformat(rec["expires_at"]))

    def _revoke_jti(self, jti: str, exp: int | None):
        self.revoked.add(jti)
        if self.db is not None:
            from .db import revoked_tokens
            self.db.upsert(revoked_tokens, {"jti": jti, "revoked_at": utcnow(),
                                            "expires_at": datetime.fromtimestamp(exp, timezone.utc).replace(tzinfo=None) if exp else None})

    # ---------- 令牌 ----------
    def _sign(self, payload: dict) -> str:
        body = _b64(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode())
        sig = _b64(hmac.new(self.secret, body.encode(), hashlib.sha256).digest())
        return f"{body}.{sig}"

    def _decode(self, token: str) -> dict:
        try:
            body, sig = token.split(".")
            good = _b64(hmac.new(self.secret, body.encode(), hashlib.sha256).digest())
            if not hmac.compare_digest(good, sig):
                raise ValueError
            payload = json.loads(_unb64(body))
        except (ValueError, json.JSONDecodeError):
            raise AuthError(401, "INVALID_TOKEN", "登录凭证无效") from None
        if payload.get("exp", 0) < time.time():
            raise AuthError(401, "TOKEN_EXPIRED", "登录已过期，请重新登录")
        if payload.get("jti") in self.revoked:
            raise AuthError(401, "TOKEN_REVOKED", "凭证已注销或被撤销")
        return payload

    # ---------- 登录 ----------
    def login(self, username: str, password: str) -> tuple[str, Principal]:
        now = time.time()
        fails = [t for t in self.login_failures.get(username, []) if now - t < 300]
        if len(fails) >= 5:
            raise AuthError(429, "TOO_MANY_ATTEMPTS", "登录失败次数过多，请 5 分钟后再试")
        u = self.users.get(username)
        if not u or not hmac.compare_digest(u.pw_hash, _hash_pw(password, u.salt)):
            self.login_failures[username] = fails + [now]
            raise AuthError(401, "BAD_CREDENTIALS", "用户名或密码错误")
        if not u.active:
            raise AuthError(403, "ACCOUNT_DISABLED", "账号已停用，请联系管理员")
        self.login_failures.pop(username, None)
        payload = {"sub": u.username, "kind": "human", "jti": uuid.uuid4().hex, "exp": int(now + SESSION_TTL)}
        return self._sign(payload), self._principal(payload)

    def logout(self, p: Principal):
        self._revoke_jti(p.jti, int(time.time() + SESSION_TTL))

    # ---------- 智能体委托 ----------
    def issue_agent_token(self, owner: Principal, agent: str, profile: str, days: int, note: str = "") -> tuple[str, dict]:
        if owner.kind != "human":
            raise AuthError(403, "FORBIDDEN", "智能体不能再签发委托令牌")
        if not owner.has("agent:delegate"):
            raise AuthError(403, "FORBIDDEN", "没有为智能体授权的权限")
        if profile not in AGENT_PROFILES:
            raise AuthError(400, "BAD_PROFILE", f"智能体档案须为 {list(AGENT_PROFILES)}")
        days = int(min(max(days, 1), AGENT_TTL_MAX_DAYS))
        agent = (agent or AGENT_PROFILES[profile][0]).strip()[:30]
        jti = uuid.uuid4().hex
        exp = int(time.time() + days * 86400)
        token = self._sign({"sub": owner.username, "kind": "agent", "agent": agent, "profile": profile,
                            "jti": jti, "exp": exp})
        eff = self._effective(self.users[owner.username], profile)
        rec = {"jti": jti, "kind": "agent", "owner": owner.username, "owner_name": owner.name, "agent": agent,
               "profile": profile, "profile_name": AGENT_PROFILES[profile][0], "note": note[:100],
               "permissions": sorted(eff), "created_at": now_local().isoformat(timespec="seconds"),
               "expires_at": _local_iso(exp), "revoked": False, "last_used": None}
        self.agent_tokens[jti] = rec
        self._save_token(rec)
        return token, rec

    def list_agent_tokens(self, p: Principal) -> list[dict]:
        rows = [r for r in self.agent_tokens.values() if r.get("kind", "agent") == "agent"
                and (p.role == "admin" or r["owner"] == p.username)]
        return sorted(rows, key=lambda r: r["created_at"], reverse=True)

    def revoke_agent_token(self, p: Principal, jti: str) -> dict:
        r = self.agent_tokens.get(jti)
        if not r or r.get("kind", "agent") != "agent" or (p.role != "admin" and r["owner"] != p.username):
            raise AuthError(404, "NOT_FOUND", "委托令牌不存在")
        if p.kind != "human":
            raise AuthError(403, "FORBIDDEN", "智能体不能撤销委托令牌")
        r["revoked"] = True
        r["revoked_at"] = now_local().isoformat(timespec="seconds")
        self._save_token(r)
        self._revoke_jti(jti, None)
        return r

    # ---------- 采集网关 ----------
    def issue_gateway_token(self, issuer: Principal, gateway_id: str, sources: list[str], days: int = 365) -> tuple[str, dict]:
        """为采集网关签发服务令牌：只有 ingest:write，范围限定为网关负责的热源片区。签发新令牌会作废该网关的旧令牌。"""
        if issuer.kind != "human" or not issuer.has("gateway:manage"):
            raise AuthError(403, "FORBIDDEN", "只有管理员可以为采集网关签发令牌")
        return self.issue_gateway_token_system(gateway_id, sources, days, issuer.label)

    def issue_gateway_token_system(self, gateway_id: str, sources: list[str], days: int = 365,
                                   issued_by: str = "系统（演示网关模拟器）") -> tuple[str, dict]:
        for old in [r for r in self.agent_tokens.values() if r.get("kind") == "gateway" and r["owner"] == gateway_id
                    and not r.get("revoked")]:
            old["revoked"] = True
            old["revoked_at"] = now_local().isoformat(timespec="seconds")
            self._save_token(old)
            self._revoke_jti(old["jti"], None)
        jti = uuid.uuid4().hex
        exp = int(time.time() + int(min(max(days, 1), 3650)) * 86400)
        token = self._sign({"sub": gateway_id, "kind": "gateway", "jti": jti, "exp": exp})
        rec = {"jti": jti, "kind": "gateway", "owner": gateway_id, "sources": sorted(sources), "issued_by": issued_by,
               "created_at": now_local().isoformat(timespec="seconds"), "expires_at": _local_iso(exp),
               "revoked": False, "last_used": None}
        self.agent_tokens[jti] = rec
        self._save_token(rec)
        return token, rec

    # ---------- 用户管理 ----------
    def list_users(self) -> list[dict]:
        return [{"username": u.username, "name": u.name, "role": u.role, "role_name": ROLES[u.role][0],
                 "sources": sorted(u.sources) if u.sources else None, "active": u.active}
                for u in sorted(self.users.values(), key=lambda u: u.username)]

    def _check_user_fields(self, role: str, sources):
        if role not in ROLES:
            raise AuthError(400, "BAD_ROLE", f"角色须为 {list(ROLES)}")
        if sources is not None:
            bad = [x for x in sources if x not in {s.id for s in SOURCES}]
            if bad or not sources:
                raise AuthError(400, "BAD_SCOPE", "数据范围须为热源 ID 列表（如 [\"HS02\"]），全网填 null")

    def create_user(self, username: str, name: str, role: str, sources, password: str) -> dict:
        import re
        if not re.fullmatch(r"[a-z][a-z0-9_]{2,31}", username or ""):
            raise AuthError(400, "BAD_USERNAME", "用户名须为 3–32 位小写字母、数字或下划线，以字母开头")
        if username in self.users:
            raise AuthError(409, "EXISTS", f"用户 {username} 已存在")
        self._check_user_fields(role, sources)
        if len(password or "") < 8:
            raise AuthError(400, "WEAK_PASSWORD", "密码至少 8 位")
        salt = secrets.token_hex(8)
        u = User(username, (name or username).strip()[:32], role, frozenset(sources) if sources else None,
                 _hash_pw(password, salt), salt)
        self.users[username] = u
        self._save_user(u)
        return next(x for x in self.list_users() if x["username"] == username)

    def update_user(self, username: str, *, name=None, role=None, sources="__keep__", active=None) -> dict:
        u = self.users.get(username)
        if not u:
            raise AuthError(404, "NOT_FOUND", f"用户 {username} 不存在")
        new_role = role or u.role
        new_sources = u.sources if sources == "__keep__" else (frozenset(sources) if sources else None)
        self._check_user_fields(new_role, sorted(new_sources) if new_sources else None)
        if u.role == "admin" and (new_role != "admin" or active is False) and \
                sum(1 for x in self.users.values() if x.role == "admin" and x.active) <= 1:
            raise AuthError(400, "LAST_ADMIN", "不能停用或降级最后一个管理员")
        u.name = (name or u.name).strip()[:32]
        u.role, u.sources = new_role, new_sources
        if active is not None:
            u.active = bool(active)
        self._save_user(u)
        return next(x for x in self.list_users() if x["username"] == username)

    def set_password(self, username: str, password: str):
        u = self.users.get(username)
        if not u:
            raise AuthError(404, "NOT_FOUND", f"用户 {username} 不存在")
        if len(password or "") < 8:
            raise AuthError(400, "WEAK_PASSWORD", "密码至少 8 位")
        u.salt = secrets.token_hex(8)
        u.pw_hash = _hash_pw(password, u.salt)
        self._save_user(u)

    def check_password(self, username: str, password: str) -> bool:
        u = self.users.get(username)
        return bool(u and hmac.compare_digest(u.pw_hash, _hash_pw(password, u.salt)))

    # ---------- 解析主体 ----------
    @staticmethod
    def _effective(u: User, profile: str | None) -> frozenset[str]:
        role_perms = ROLES[u.role][1]
        if profile is None:
            return role_perms
        return role_perms & AGENT_PROFILES[profile][1]     # 智能体白名单 ∩ 用户权限

    def _touch(self, rec: dict):
        """记录最近使用时间；每个令牌最多每分钟写一次库。"""
        rec["last_used"] = now_local().isoformat(timespec="seconds")
        t = time.time()
        if t - self._touched.get(rec["jti"], 0) > 60:
            self._touched[rec["jti"]] = t
            self._save_token(rec)

    def _principal(self, payload: dict) -> Principal:
        kind = payload.get("kind")
        if kind == "gateway":
            rec = self.agent_tokens.get(payload["jti"])
            if rec is None or rec.get("kind") != "gateway":
                raise AuthError(401, "TOKEN_REVOKED", "网关令牌未登记或已失效，请重新签发")
            self._touch(rec)
            return Principal(payload["sub"], payload["sub"], "gateway", "gateway", frozenset(GATEWAY_ONLY),
                             frozenset(rec["sources"]), payload["jti"])
        u = self.users.get(payload.get("sub", ""))
        if not u:
            raise AuthError(401, "INVALID_TOKEN", "用户不存在")
        if not u.active:
            raise AuthError(401, "ACCOUNT_DISABLED", "账号已停用")
        if kind == "agent":
            rec = self.agent_tokens.get(payload["jti"])
            if rec is None:
                # 签名正确但不在登记簿中：一律拒绝
                raise AuthError(401, "TOKEN_REVOKED", "委托令牌未登记或已失效，请重新签发")
            self._touch(rec)
            return Principal(u.username, u.name, u.role, "agent", self._effective(u, payload["profile"]), u.sources,
                             payload["jti"], payload.get("agent"), payload["profile"])
        if kind != "human":
            raise AuthError(401, "INVALID_TOKEN", "凭证类型无效")
        return Principal(u.username, u.name, u.role, "human", self._effective(u, None), u.sources, payload["jti"])

    def authenticate(self, token: str | None) -> Principal:
        if not token:
            raise AuthError(401, "UNAUTHENTICATED", "请先登录")
        return self._principal(self._decode(token))

    def demo_accounts(self) -> list[dict]:
        out = []
        for username, name, role, sources, pw in DEMO_USERS:
            if username not in self.users or not self.check_password(username, pw):
                continue                     # 密码已被修改的演示账号不再列出
            scope = "全网" if not sources else "、".join(s.name for s in SOURCES if s.id in sources) + " 片区"
            out.append({"username": username, "name": name, "role": role, "role_name": ROLES[role][0],
                        "scope": scope, "password": pw})
        return out


def _local_iso(epoch: float) -> str:
    from .sim.history import TZ
    return datetime.fromtimestamp(epoch, TZ).replace(tzinfo=None).isoformat(timespec="seconds")
