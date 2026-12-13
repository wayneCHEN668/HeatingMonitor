"""采集网关模拟器：在没有真实 SCADA 的情况下，按《SCADA对接指南》的接口与平台对接，用于演示和端到端测试。"""
from .sim import GatewaySimulator

__all__ = ["GatewaySimulator"]
