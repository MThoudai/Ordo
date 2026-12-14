"""只用该轮真实执行记录给出排查方向，不向模型泄露标注或改变评分。"""
from datetime import datetime, timezone

from core.redaction import redact
from evaluation.ranking import normalize


def _role(value):
    return getattr(value, "value", value)


def build_trace(req, result, case):
    primary = _role(getattr(result, "primary_agent", None) or result.agent_type)
    helpers = [_role(role) for role in getattr(result, "supporting_agents", [])]
    roles = req.evaluation_roles or []
    findings = []

    def flag(stage, detail, **fields):
        findings.append(dict(stage=stage, detail=detail, **fields))

    if case.get("expected_agent") and primary != case["expected_agent"]:
        flag("routing", "主角色与预期不符", expected=case["expected_agent"], actual=primary)
    expected = case.get("expected_helpers")
    if expected is not None and set(helpers) != set(expected):
        flag("routing", "辅助角色与预期不符", expected=expected, actual=helpers)
    if not roles or {primary, *helpers} - {r["agent_type"] for r in roles}:
        flag("unverified", "待核实，缺少角色回答记录，可能在路由前已返回澄清")

    searches = [(role, tool) for role in roles for tool in role.get("tools", [])
                if tool.get("tool_name") == "search_knowledge_base"]
    complete = bool(searches) and all(
        t.get("success") and t.get("result_success") is not False
        and isinstance((t.get("retrieval") or {}).get("chunks"), list)
        and isinstance((t.get("retrieval") or {}).get("candidates"), list) for _, t in searches)
    for role, tool in searches:
        if not tool.get("success") or tool.get("result_success") is False:
            flag("unverified", "待核实，知识检索工具没有成功返回", agent_type=role["agent_type"],
                 tool_use_id=tool.get("tool_use_id"))

    def contains(items, target):
        return any(target in normalize(chunk.get("content") or "") for chunk in items if isinstance(chunk, dict))

    for index, group in enumerate(case.get("evidence_groups") or [], 1):
        for span in group:
            target = normalize(span)
            if not target or target in normalize(result.response):
                continue
            ref = {"group": index, "span": span}
            speakers = [r["agent_type"] for r in roles if target in normalize(r.get("answer") or "")]
            if len(roles) > 1 and speakers:
                flag("composition", "角色答复含原文，合成回复未逐字保留，建议核对语义", agents=speakers, **ref)
                continue
            delivered, candidates = [], []
            for role, tool in searches:
                search = tool.get("retrieval") or {}
                link = dict(agent_type=role["agent_type"], tool_use_id=tool.get("tool_use_id"))
                if contains(search.get("chunks", []), target):
                    delivered.append(link)
                if contains(search.get("candidates", []), target):
                    candidates.append(link)
            if delivered:
                flag("generation", "检索结果含原文，角色未逐字复述，建议核对生成内容", calls=delivered, **ref)
            elif not complete:
                flag("unverified", "待核实，缺少完整的检索记录", **ref)
            elif candidates:
                flag("rerank", "候选中有原文，重排或截取后丢失", calls=candidates, **ref)
            else:
                flag("retrieval", "候选中未找到原文，建议检查改写、切块与召回", **ref)
    return redact(dict(
        source="orchestrator", timestamp=datetime.now(timezone.utc).isoformat(), request_id=req.request_id,
        primary=primary, helpers=helpers, reason=getattr(result, "routing_reason", ""),
        roles=roles, final_answer=result.response, findings=findings,
        match_rule="原文匹配仅供排查，需核对同义表达",
    ))
