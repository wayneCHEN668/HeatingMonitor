"""运行：python -m gateway_sim [--platform http://127.0.0.1:8000] [--tokens-file data/gateway_tokens.json]

平台以 HEATNET_SOURCE=scada 启动且为演示模式时，会把各网关的令牌写到数据目录 gateway_tokens.json，
模拟器默认从那里读取；也可以用 --token 逐个传入（管理员在“接入管理”页签发）。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gateway_sim.sim import GatewaySimulator  # noqa: E402


def main():
    p = argparse.ArgumentParser(description="热网采集网关模拟器")
    p.add_argument("--platform", default=os.environ.get("HEATNET_API", "http://127.0.0.1:8000"))
    p.add_argument("--tokens-file", default=str(Path(os.environ.get("HEATNET_DATA_DIR") or ROOT / "data") / "gateway_tokens.json"))
    p.add_argument("--token", action="append", default=[], help="网关令牌，可重复")
    p.add_argument("--interval", type=float, default=2.0, help="上报周期（秒）")
    p.add_argument("--serve", type=int, default=0, help="启动网关侧推送接口的端口（0 表示只用拉取模式）")
    p.add_argument("--local", default="", help="处于就地控制的站，逗号分隔，如 ST08")
    p.add_argument("--offline", default="", help="通讯中断的站，逗号分隔")
    p.add_argument("--mismatch", default="", help="回读与设定不一致的站（模拟控制器限幅）")
    p.add_argument("--no-confirm", default="", help="写入后不确认的站（模拟回读超时）")
    a = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    tokens = list(a.token)
    if not tokens:
        f = Path(a.tokens_file)
        if not f.exists():
            sys.exit(f"找不到网关令牌文件 {f}：请以 HEATNET_SOURCE=scada 启动平台（演示模式会自动生成），或用 --token 传入")
        tokens = list(json.loads(f.read_text()).values())
    split = lambda s: {x.strip() for x in s.split(",") if x.strip()}  # noqa: E731
    sim = GatewaySimulator(tokens, a.platform, local=split(a.local), offline=split(a.offline),
                           mismatch=split(a.mismatch), no_confirm=split(a.no_confirm))
    if a.serve:
        import uvicorn
        threading.Thread(target=uvicorn.run, args=(sim.app(),), kwargs={"host": "127.0.0.1", "port": a.serve,
                                                                         "log_level": "warning"}, daemon=True).start()
        logging.info("网关侧推送接口：http://127.0.0.1:%s/scada/v1", a.serve)
    sim.run(a.interval)


if __name__ == "__main__":
    main()
