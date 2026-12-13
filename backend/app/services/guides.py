"""操作引导（设计文档第八节 guide_show_steps）：在平台页面上叠加分步引导。

每个引导给出所在页面、所需权限和步骤；步骤的 target 是页面元素上的 data-guide 属性，前端用 Element Plus Tour 逐步高亮。
页面上找不到的步骤（例如权限不足导致按钮不显示）会被跳过，并提示用户联系有权限的同事。
"""
from __future__ import annotations

GUIDES: dict[str, dict] = {
    "climate_curve": {
        "title": "修改气候补偿曲线", "route": "/stations/ST01", "perm": "control:draft",
        "steps": [
            {"target": "station-control", "title": "打开远程控制", "text": "在热力站详情页右侧找到“远程控制”区域。"},
            {"target": "curve-editor", "title": "调整曲线", "text": "拖动曲线上的点，或点“载入 AI 推荐”使用一站一策优化结果。单点单次调整不超过 8℃。"},
            {"target": "command-submit", "title": "生成草案并校验", "text": "点击下发后系统先生成草案并做安全校验（限值、变化率、仿真验证）。"},
            {"target": "command-wizard", "title": "审批与下发", "text": "L2 站需值班调度长在“调控与审计 → 待审批”批准；L3 站校验通过自动签发。下发后跟踪效果，必要时回滚。"},
        ]},
    "valve_opening": {
        "title": "下发调节阀开度", "route": "/stations/ST02", "perm": "control:draft",
        "steps": [
            {"target": "station-control", "title": "打开远程控制", "text": "在热力站详情页找到“远程控制”。"},
            {"target": "valve-control", "title": "设置阀门开度", "text": "选择阀门开度并输入目标值（5–100%，单次不超过 20%）。设定后站点切换为手动阀位。"},
            {"target": "command-submit", "title": "生成草案", "text": "提交后按五步链路执行：草拟 → 校验 → 审批 → 下发 → 跟踪。"},
        ]},
    "approve_command": {
        "title": "审批调控请求", "route": "/commands", "perm": "control:approve",
        "steps": [
            {"target": "tab-pending", "title": "待审批", "text": "这里列出调度员和智能体提交的调控请求。"},
            {"target": "pending-list", "title": "核对请求", "text": "查看申请人、理由、安全校验结果和仿真前后对比。"},
            {"target": "approve-button", "title": "批准或驳回", "text": "批准后系统签发一次性令牌（10 分钟有效），申请方凭令牌下发。"},
        ]},
    "breaker_reset": {
        "title": "复核并解除熔断", "route": "/commands?tab=breaker", "perm": "control:approve",
        "steps": [
            {"target": "tab-breaker", "title": "熔断状态", "text": "查看各管网是否熔断及原因（回滚过多或数据缺失）。"},
            {"target": "breaker-card", "title": "复核原因", "text": "确认数据采集已恢复、反复回滚的原因已查明。"},
            {"target": "breaker-reset", "title": "填写结论并解除", "text": "填写复核结论后解除；最近 10 分钟数据缺失率仍超阈值时不允许解除。"},
        ]},
    "generate_report": {
        "title": "生成运行报告", "route": "/reports", "perm": "report:write",
        "steps": [
            {"target": "report-type", "title": "选择报告类型", "text": "日报、周报、节能分析；事故报告需要审计权限。"},
            {"target": "report-scope", "title": "选择范围与期间", "text": "全网、热源或热力站；周报和节能报告选择日期区间。"},
            {"target": "report-generate", "title": "生成", "text": "报告中的每个数字都与计算结果逐一核对，打印版可另存为 PDF。"},
        ]},
    "dispatch_workorder": {
        "title": "派发维修工单", "route": "/ops", "perm": "ops:write",
        "steps": [
            {"target": "wo-create", "title": "新建工单", "text": "选择对象、类型、优先级并填写描述；同一对象同类型未完成工单不会重复创建。"},
            {"target": "wo-table", "title": "打开工单", "text": "点击工单查看详情和派单推荐（技能、距离、负载）。"},
            {"target": "wo-assign", "title": "派单", "text": "在推荐人员旁点“派给他”。完结工单须填写处理结果。"},
        ]},
    "register_request": {
        "title": "登记客服诉求", "route": "/service", "perm": "service:write",
        "steps": [
            {"target": "sr-customer", "title": "查询用户", "text": "输入用户号、手机号或完整地址，查看用户 360（默认脱敏）。"},
            {"target": "sr-text", "title": "记录原话", "text": "原样记录用户原话，不要改写。"},
            {"target": "sr-register", "title": "登记并分类", "text": "系统按 SVC-01 规则分类并给出建议动作；转人工或低置信时请人工判断。"},
        ]},
    "gateway_token": {
        "title": "为采集网关签发令牌", "route": "/integration", "perm": "gateway:manage",
        "steps": [
            {"target": "gw-table", "title": "网关列表", "text": "查看各网关在线状态、点位完整率和待执行指令。"},
            {"target": "gw-token", "title": "签发令牌", "text": "签发后旧令牌立即作废；令牌只显示一次，请配置到网关。"},
            {"target": "gw-points", "title": "点表", "text": "核对现场位号与标准点位的对应关系，或用“点位映射助手”生成建议。"},
        ]},
}


def list_guides(has) -> list[dict]:
    return [{"task": k, "title": g["title"], "route": g["route"], "steps": len(g["steps"]), "allowed": has(g["perm"])}
            for k, g in GUIDES.items()]


def get_guide(task: str) -> dict | None:
    g = GUIDES.get(task)
    return {"task": task, **g} if g else None
