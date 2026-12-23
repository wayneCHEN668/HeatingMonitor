"""报警确认要进历史记录：恢复后、重启后都查得到是谁在什么时候确认的。"""
import pytest

from app.db import Database, alarm_log
from app.sim.history import HistoryStore
from app.sim.realtime import Engine


@pytest.fixture(scope="module")
def db():
    return Database()


@pytest.fixture(scope="module")
def store():
    return HistoryStore(seed=1)


class Source:
    """可控的外部报警源：levels 里有哪个代码，就报哪个级别。"""

    def __init__(self, engine):
        self.engine, self.levels = engine, {}
        engine.alarm_hooks.append(lambda: [(lv, code, "ST01", "测试站", "确认测试") for code, lv in self.levels.items()])

    def set(self, **levels):
        self.levels = levels
        self.engine.tick(0.0)


def history(engine, code):
    return [a for a in engine.alarm_log if a["code"] == code]


def stored(db, code):
    return [r for r in db.rows(alarm_log.select().order_by(alarm_log.c.log_id)) if r["code"] == code]


def test_ack_is_recorded_and_survives_clearing(db, store):
    e = Engine(store, db=db)
    src = Source(e)
    src.set(ACK1=2)
    assert e.ack("ST01-ACK1", "张三")
    at = history(e, "ACK1")[0]["acked_ts"]
    assert e.ack("ST01-ACK1", "李四")                      # 重复确认保留第一次的人和时间
    src.set()                                              # 恢复
    for a in (history(e, "ACK1")[0], stored(db, "ACK1")[0]["data"]):
        assert a["acked"] and a["acked_by"] == "张三" and a["acked_ts"] == at and not a["active"]
    assert not e.ack("ST01-ACK1", "张三")                  # 已恢复的不能再确认

    src.set(ACK1=2)                                        # 再次发生是新事件
    assert not e.alarms["ST01-ACK1"]["acked"]
    src.set()


def test_ack_survives_restart(db, store):
    first = Engine(store, db=db)
    src = Source(first)
    src.set(KEEP=2, WORSE=2, GONE=2)
    for code in ("KEEP", "WORSE", "GONE"):
        first.ack(f"ST01-{code}", "张三")

    second = Engine(store, db=db)                          # 重启
    old = history(second, "KEEP")[0]
    assert old["acked"] and old["acked_by"] == "张三" and not old["active"]
    src = Source(second)
    src.set(KEEP=2, WORSE=1)                               # WORSE 升级了，GONE 在停机期间已恢复
    assert second.alarms["ST01-KEEP"]["acked"] and second.alarms["ST01-KEEP"]["acked_by"] == "张三"
    assert not second.alarms["ST01-WORSE"]["acked"], "比确认时更严重的报警要重新确认"
    second._restore_until = 0                              # 过了恢复窗口
    src.set(KEEP=2, WORSE=1, GONE=2)
    assert not second.alarms["ST01-GONE"]["acked"]

    third = Engine(store, db=db)                           # 连续重启，确认仍在
    src = Source(third)
    src.set(KEEP=2)
    assert third.alarms["ST01-KEEP"]["acked"]
    src.set()


def test_long_running_alarm_keeps_its_record(db, store, monkeypatch):
    """长时间未恢复的报警会被挤出内存里的历史列表，确认和恢复仍要写进库里。"""
    monkeypatch.setattr(Engine, "ALARM_LOG_KEEP", 3)
    e = Engine(store, db=db)
    src = Source(e)
    src.set(LONG=2)
    for i in range(5):
        src.set(LONG=2, **{f"N{i}": 3})
    assert not history(e, "LONG")
    assert e.ack("ST01-LONG", "张三")
    src.set()
    row = stored(db, "LONG")[-1]
    assert not row["active"] and row["cleared_ts"] and row["data"]["acked_by"] == "张三"
