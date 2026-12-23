"""实时引擎的并发：多线程推进时报警不出错、不重复；读快照的线程看不到半成品。"""
import threading
import time

import pytest

from app.sim.history import HistoryStore
from app.sim.realtime import Engine

KEY = "ST01-TEST"


class SlowDict(dict):
    def get(self, key, default=None):
        value = super().get(key, default)
        if key == KEY:
            time.sleep(0.05)
        return value

    def pop(self, key, *default):
        if key == KEY:
            time.sleep(0.05)
        return super().pop(key, *default)


@pytest.fixture(scope="module")
def engine():
    return Engine(HistoryStore(seed=1))


def run_together(*targets):
    """同时放行若干线程，返回线程里抛出的异常。"""
    barrier, errors = threading.Barrier(len(targets)), []

    def wrap(fn):
        def inner():
            barrier.wait()
            try:
                fn()
            except Exception as e:  # noqa: BLE001
                errors.append(e)
        return inner

    threads = [threading.Thread(target=wrap(fn)) for fn in targets]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return errors


def test_concurrent_ticks_raise_and_clear_alarm_once(engine, monkeypatch):
    on = [False]
    monkeypatch.setattr(engine, "alarm_hooks", [lambda: [(3, "TEST", "ST01", "测试站", "并发测试")] if on[0] else []])
    # 在“查到 → 写入”“遍历到 → 删除”之间停一下，让竞态每次都能复现
    engine.alarms = SlowDict(engine.alarms)        # 不还原：换回旧字典会和引擎里的历史记录索引对不上
    tick = lambda: engine.tick(0.0)  # noqa: E731
    rounds = 5
    for _ in range(rounds):
        for state in (True, False):
            on[0] = state
            assert run_together(tick, tick) == []
    logs = [a for a in engine.alarm_log if a["id"] == KEY]
    assert len(logs) == rounds                                  # 每次出现只记一条
    assert not any(a["active"] for a in logs) and KEY not in engine.alarms


def test_readers_never_see_partial_snapshot(engine, monkeypatch):
    original = engine.today_totals
    monkeypatch.setattr(engine, "today_totals", lambda: (time.sleep(0.02), original())[1])
    done, missing = threading.Event(), set()

    def read():
        while not done.is_set():
            missing.update({"alarms", "today", "stations", "network"} - engine.snapshot.keys())
            time.sleep(0.001)

    def write():
        for _ in range(10):
            engine.tick(0.0)
        done.set()

    assert run_together(read, write) == []
    assert not missing, f"读到了缺字段的快照：{missing}"
