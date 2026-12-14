"""专项评测。历史与当前运行均从逐题记录计分，不读取历史汇总分。"""
from collections import Counter
from copy import copy
import hashlib
import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from evaluation import ranking

Scope = Literal["intent", "route_fixed", "route_linked", "retrieval", "answer", "experiment"]
Role = Literal["general", "technical", "collaboration", "escalation"]
Text = Annotated[str, Field(pattern=r"\S", max_length=16000)]
ROUTES = ("route_fixed", "route_linked")


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Review(_Input):
    case_id: Text = Field(max_length=128)
    answer_sha256: str = Field(pattern="^[a-f0-9]{64}$")
    verdict: Literal["correct", "partial", "wrong"]
    reason: Text


class SpecialCase(_Input):
    case_id: Text = Field(max_length=128)
    message: Text
    scopes: list[Scope] | None = Field(default=None, min_length=1)
    expected_intent: Text | None = None
    expected_primary: Role | None = None
    expected_helpers: list[Role] | None = None
    expected_roles: list[Role] | None = Field(default=None, min_length=1)
    expected_clarification: StrictBool | None = None
    fixed_intent: dict | None = None
    agent: Literal["general", "technical", "collaboration"] | None = None
    rubric: Text | None = None
    evidence_groups: list[list[str]] | None = None
    replay: dict | None = None
    review: Review | None = None


class SpecialInput(_Input):
    dataset_version: Text = Field(max_length=256)
    source_versions: dict[Text, Text] | None = Field(default=None, max_length=32)
    mode: Literal["live", "replay"]
    scopes: list[Scope] = Field(min_length=1)
    cases: list[SpecialCase] = Field(min_length=1, max_length=500)
    max_model_calls: int = Field(default=0, strict=True, ge=0)

    @model_validator(mode="after")
    def validate_cases(self):
        if "experiment" in self.scopes and (self.scopes != ["experiment"] or self.mode != "live"):
            raise ValueError("experiment 仅支持 live，须单独运行")
        if self.mode == "live" and self.source_versions is not None:
            raise ValueError("live 不接受 source_versions")
        if len(self.model_dump_json().encode()) > 8 * 1024 * 1024:
            raise ValueError("专项评测输入超过 8 MiB")
        errors, seen, selected = [], set(), set()
        if len(set(self.scopes)) != len(self.scopes):
            errors.append("scopes 重复")
        for case in self.cases:
            scopes = case.scopes or self.scopes
            selected.update(scopes)
            issues = _issues(case, scopes, self.mode)
            if case.case_id in seen:
                issues.append("case_id 重复")
            seen.add(case.case_id)
            if len(set(scopes)) != len(scopes) or not set(scopes) <= set(self.scopes):
                issues.append("scopes 重复或超出任务范围")
            if issues:
                errors.append(f"{case.case_id} 缺失或无效字段 " + ", ".join(issues))
        if set(self.scopes) - selected:
            errors.append("评测项没有对应题目 " + ", ".join(sorted(set(self.scopes) - selected)))
        if errors:
            raise ValueError("；".join(errors))
        return self


class _Fixed(_Input):
    intent: Text
    entities: dict[str, list[str]]
    urgency: int | str
    confidence: float = Field(default=1, ge=0, le=1)
    intent_group: Text | None = None

    def as_request_fields(self):
        from core.intent_recognizer import IntentCategory, IntentRecognizer, UrgencyLevel

        intent = IntentCategory(self.intent)
        urgency = (UrgencyLevel[self.urgency.upper()] if isinstance(self.urgency, str)
                   else UrgencyLevel(self.urgency))
        return dict(intent=intent, intent_group=self.intent_group or IntentRecognizer._intent_group(intent),
                    entities=self.entities, urgency=urgency, intent_confidence=self.confidence)


class _Decision(BaseModel):
    primary: Role
    helpers: list[Role]
    clarification: StrictBool


def _issues(case, scopes, mode):
    errors = []
    replay = case.replay or {}
    if mode == "live" and (case.replay is not None or case.review is not None):
        errors.append("live 不接受 replay/review")
    if mode == "live" and {"retrieval", "answer", "experiment"}.intersection(scopes) and len(case.message) > 2000:
        errors.append("message 超出知识检索 2000 字符限制")
    if "intent" in scopes:
        from core.intent_recognizer import IntentCategory

        if not case.expected_intent or (mode == "live" and case.expected_intent not in {i.value for i in IntentCategory}):
            errors.append("expected_intent")
        if mode == "replay":
            item = replay.get("intent")
            if not isinstance(item, dict) or not _has_text(item.get("predicted")):
                errors.append("replay.intent.predicted")
            elif not isinstance(item.get("candidates", {}), dict):
                errors.append("replay.intent.candidates")
    if set(ROUTES).intersection(scopes):
        if all(v is None for v in (case.expected_primary, case.expected_helpers,
                                    case.expected_roles, case.expected_clarification)):
            errors.append("expected_primary / expected_helpers / expected_roles / expected_clarification")
        helpers = case.expected_helpers or []
        roles = case.expected_roles or []
        if case.expected_primary in helpers or len(set(helpers)) != len(helpers):
            errors.append("expected_helpers")
        if len(set(roles)) != len(roles):
            errors.append("expected_roles")
        if roles and ((case.expected_primary and case.expected_primary not in roles)
                      or not set(helpers).issubset(roles)
                      or (case.expected_helpers is not None and len(roles) != len(helpers) + 1)):
            errors.append("expected_roles 与主辅标注冲突")
        if mode == "live" and "route_fixed" in scopes:
            try:
                _Fixed.model_validate(case.fixed_intent, strict=True).as_request_fields()
            except (KeyError, ValueError):
                errors.append("fixed_intent (intent, entities, urgency, confidence)")
        if mode == "replay":
            for name in set(ROUTES).intersection(scopes):
                try:
                    d = _Decision.model_validate(replay.get(name))
                    if d.primary in d.helpers or len(set(d.helpers)) != len(d.helpers):
                        raise ValueError
                except ValueError:
                    errors.append(f"replay.{name} (primary, helpers, clarification)")
    if "retrieval" in scopes or "experiment" in scopes:
        if case.evidence_groups is None or ("experiment" in scopes and not case.evidence_groups) or any(
            not group or not all(ranking.normalize(span) for span in group) for group in case.evidence_groups
        ):
            errors.append("evidence_groups")
    if "answer" in scopes:
        if not case.agent:
            errors.append("agent")
        if not case.rubric:
            errors.append("rubric")
        if mode == "replay" and not _has_text(replay.get("answer")):
            errors.append("replay.answer")
    if mode == "replay" and {"retrieval", "answer"}.intersection(scopes):
        chunks = replay.get("chunks")
        if not isinstance(chunks, list) or not all(
            isinstance(chunk, dict) and _has_text(chunk.get("content")) for chunk in chunks
        ):
            errors.append("replay.chunks[].content")
        elif not ranking.valid_ranking(replay):
            errors.append("replay.candidates / rerank_order / diagnostics")
    if mode == "replay" and case.review:
        if "answer" not in scopes or case.review.case_id != case.case_id:
            errors.append("review.case_id / answer")
        if _has_text(replay.get("answer")) and case.review.answer_sha256 != _answer_hash(replay["answer"]):
            errors.append("review.answer_sha256")
    return errors


def _has_text(value):
    return isinstance(value, str) and bool(value.strip())


def _calls(spec, case):
    if spec.mode == "replay":
        return 0
    scopes = set(case.scopes or spec.scopes)
    return (int(bool(scopes & {"intent", "route_linked"}))
            + 2 * bool(scopes & {"retrieval", "answer", "experiment"}) + int("answer" in scopes))


def plan_special(spec):
    calls = sum(_calls(spec, case) for case in spec.cases)
    return {
        "total": len(spec.cases), "estimated_model_calls": calls,
        "max_model_calls": spec.max_model_calls, "within_budget": calls <= spec.max_model_calls,
        "scope_counts": dict(Counter(s for c in spec.cases for s in c.scopes or spec.scopes)),
    }


def _ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def _answer_hash(answer):
    # 保留空白、标点和 Markdown，只有逐字相同的答案可沿用判定。
    return hashlib.sha256(answer.encode("utf-8")).hexdigest()


class _StageFailure(RuntimeError):
    """只向任务报告返回固定的失败阶段，不传出供应商错误原文。"""


class _Budget:
    """逐次计数。SDK 关闭内部重试，改写或重排跳过时不扣额度。"""

    def __init__(self, limit):
        self.limit, self.used = limit, 0

    def client(self, client):
        from types import SimpleNamespace

        if hasattr(client, "with_options"):
            client = client.with_options(max_retries=0)

        async def create(**request):
            if self.used >= self.limit:
                raise _StageFailure("budget")
            self.used += 1
            return await client.messages.create(**request)

        return SimpleNamespace(messages=SimpleNamespace(create=create),
                               base_url=getattr(client, "base_url", ""))


async def _recognize(recognizer, message, budget, history=None):
    """只在副本上观察投票输入，隔离线上缓存和远端向量调用。"""
    rec = copy(recognizer)
    candidates = {}
    if hasattr(rec, "client"):
        rec.client = budget.client(rec.client)
    if hasattr(rec, "_embedding"):
        rec._embedding = copy(rec._embedding)
        rec._embedding.enabled = False
    if hasattr(rec, "_vote"):
        rec._cache, rec._cache_expiries = {}, {}
        vote = rec._vote

        def capture(llm, emb, pat):
            for key, candidate in (("llm", llm), ("embedding", emb), ("pattern", pat)):
                candidates[key] = {**candidate, "intent": candidate["intent"].value}
            return vote(llm, emb, pat)

        rec._vote = capture
    result = await rec.recognize(message, history=history) if history else await rec.recognize(message)
    if candidates.get("llm", {}).get("failed"):
        raise _StageFailure("intent")
    return result, dict(predicted=result.intent.value, confidence=result.confidence,
                        candidates=candidates, reasoning=result.reasoning)


def _route(orchestrator, case, fields):
    from agents.agent_orchestrator import Request
    from core.conversation_state import merge_state

    req = Request(message=case.message, user_id="eval", conv_id=case.case_id, **fields)
    req.conversation_state = merge_state({}, req.entities, req.intent_group, req.message, req.request_id)
    req.entities = req.conversation_state["entities"]
    clarify = orchestrator._needs_clarification(req)
    # 编排器触发程序澄清时由 general 直接返回，不再选择协作角色。
    decision = None if clarify else orchestrator._route_decision(req)
    return {
        "primary": "general" if clarify else decision.primary_agent.value,
        "helpers": [] if clarify else sorted(role.value for role in decision.supporting_agents),
        "clarification": clarify, "reason": "程序触发澄清" if clarify else decision.reason,
        "intent": req.intent.value, "entities": req.entities,
        "urgency": req.urgency.value, "confidence": req.intent_confidence,
    }


async def _generate(agent, case_id, message, items):
    from agents.agent_orchestrator import Request
    from core.llm_utils import completed_text, short_task_options
    from core.response_guidance import clean_guidance_reply

    req = Request(message=message, user_id="eval", conv_id=case_id)
    system = agent._build_system_prompt(req) + (
        "\n[本轮必须答复] 不再调用工具。根据已有有效资料直接回答，保留来源；"
        "资料不足时给出有依据的部分答案并说明缺失项，不补造菜单或业务结果。"
        "优先核心结论和不超过6条步骤，简短收尾。"
    )
    messages = [
        {"role": "user", "content": "[角色输入契约]\n" + agent._build_role_packet(req)},
        {"role": "assistant", "content": "好的，我会按照该角色的输入和输出契约处理。"},
        {"role": "user", "content": "[已检索到的知识库资料]\n"
         + json.dumps(items, ensure_ascii=False) + "\n\n[用户问题]\n" + message},
    ]
    response = await agent._client.messages.create(
        model=agent._model, max_tokens=agent.profile.max_tokens,
        temperature=agent.profile.temperature, system=system, messages=messages,
        **short_task_options(agent._client, agent._model),
    )
    return clean_guidance_reply(completed_text(response), message)


async def _live(case, scopes, orchestrator, recognizer, tool_manager, budget):
    replay = {}
    if "intent" in scopes or "route_linked" in scopes:
        result, replay["intent"] = await _recognize(recognizer, case.message, budget)
        if "route_linked" in scopes:
            fields = dict(intent=result.intent, urgency=result.urgency, intent_group=result.intent_group,
                          entities=result.entities, intent_confidence=result.confidence)
            replay["route_linked"] = _route(orchestrator, case, fields)
    if "route_fixed" in scopes:
        fields = _Fixed.model_validate(case.fixed_intent).as_request_fields()
        replay["route_fixed"] = _route(orchestrator, case, fields)
    if "retrieval" in scopes or "answer" in scopes or "experiment" in scopes:
        from tooling.tool_manager import capture_retrieval

        manager = copy(tool_manager)
        if hasattr(manager, "_client"):
            manager._client = budget.client(manager._client)
        with capture_retrieval() as records:
            if "experiment" in scopes:
                return await ranking.experiment(case, manager, budget)
            result = await manager.search_with_rewrite("knowledge_search", case.message, top_k=5)
        if records:
            replay.update(records[-1])
        diagnostics = getattr(result, "diagnostics", None) or {}
        if ((not result.success and not diagnostics.get("empty_result")) or not isinstance(result.data, list)
                or not all(isinstance(d, dict) and _has_text(d.get("content")) for d in result.data[:5])):
            raise _StageFailure("retrieval")
        if diagnostics.get("rewrite", {}).get("status") == "fallback":
            raise _StageFailure("rewrite")
        replay["chunks"] = result.data[:5]
        if not records:
            replay["diagnostics"] = {k: {key: value for key, value in info.items() if key != "error"}
                                     for k, info in diagnostics.items() if isinstance(info, dict)}
        if "answer" in scopes:
            from agents.agent_orchestrator import AgentType

            agent = copy(orchestrator._pool[AgentType(case.agent)][0])
            agent._client = budget.client(agent._client)
            replay["answer"] = await _generate(agent, case.case_id, case.message, replay["chunks"])
            if not _has_text(replay["answer"]):
                raise _StageFailure("answer")
    return replay


def _route_detail(case, actual):
    helpers = set(actual["helpers"])
    roles = helpers | {actual["primary"]}
    checks = {}
    if case.expected_primary is not None:
        checks["primary"] = actual["primary"] == case.expected_primary
    if case.expected_helpers is not None:
        checks["helpers"] = helpers == set(case.expected_helpers)
    if case.expected_roles is not None:
        # 旧样本只标注无序集合，无法据此反推主角色。
        checks["role_set"] = roles == set(case.expected_roles)
    role_passed = all(checks.values()) if checks else None
    if case.expected_clarification is not None:
        checks["clarification"] = actual["clarification"] == case.expected_clarification
    return {
        "expected_primary": case.expected_primary, "expected_helpers": case.expected_helpers,
        "expected_roles": case.expected_roles, "expected_clarification": case.expected_clarification,
        "score": {"primary": actual["primary"], "helpers": sorted(helpers),
                  "clarification": actual["clarification"]},
        "checks": checks, "role_passed": role_passed, "passed": all(checks.values()),
    }


def _score_case(case, scopes, replay):
    if "experiment" in scopes:
        return dict(case_id=case.case_id, message=case.message, experiment=replay)
    if "retrieval" in scopes or "answer" in scopes:
        replay = {**replay, "chunks": replay["chunks"][:5]}
    row = dict(case_id=case.case_id, message=case.message, replay=replay)
    if "intent" in scopes:
        predicted = replay["intent"]["predicted"]
        row["intent"] = dict(expected=case.expected_intent, predicted=predicted,
                             passed=predicted == case.expected_intent, score=predicted)
    for scope in ROUTES:
        if scope in scopes:
            row[scope] = _route_detail(case, replay[scope])
            if scope == "route_fixed":
                row[scope]["fixed_intent"] = case.fixed_intent
    if "retrieval" in scopes:
        row["retrieval"] = ranking.retrieval_detail(case.evidence_groups, replay)
    if "answer" in scopes:
        row["answer_sha256"] = _answer_hash(replay["answer"])
        row["answer"] = dict(agent=case.agent, rubric=case.rubric, score="pending")
        if case.review:
            _record_review(row, case.review)
    return row


def _record_review(row, review):
    row["answer"].update(score=review.verdict, review=review.model_dump())


def _route_summary(rows, scope):
    details = [row[scope] for row in rows]
    checks = [d["checks"] for d in details]
    primary = [c["primary"] for c in checks if "primary" in c]
    annotated = [d for d in details if "helpers" in d["checks"]]
    selected = sum(len(d["score"]["helpers"]) for d in annotated)
    expected = sum(len(d["expected_helpers"]) for d in annotated)
    hits = sum(len(set(d["score"]["helpers"]) & set(d["expected_helpers"])) for d in annotated)
    exact = [c["primary"] and c["helpers"] for c in checks if "primary" in c and "helpers" in c]
    sets = [c["role_set"] for c in checks if "role_set" in c]
    missed, extra = [], []
    for row in rows:
        d = row[scope]
        if d["checks"].get("clarification") is False:
            (missed if d["expected_clarification"] else extra).append(row["case_id"])
    metrics = {
        "total": len(rows), "passed": sum(d["passed"] for d in details),
        "role_passed": sum(d["role_passed"] is True for d in details),
        "role_total": sum(d["role_passed"] is not None for d in details),
        "primary_accuracy": _ratio(sum(primary), len(primary)), "primary_total": len(primary),
        "helper_precision": _ratio(hits, selected), "helper_selected": selected,
        "helper_recall": _ratio(hits, expected), "helper_expected": expected, "helper_hits": hits,
        "exact_match": _ratio(sum(exact), len(exact)), "exact_total": len(exact),
        "role_set_match": _ratio(sum(sets), len(sets)), "role_set_total": len(sets),
        "missed_clarification": len(missed), "extra_clarification": len(extra),
        "clarification_total": sum("clarification" in c for c in checks),
    }
    return metrics, {"missed_clarification": missed, "extra_clarification": extra}


def _intent_summary(rows):
    from evaluation.evaluator import IntentEvaluator

    details = [dict(message=r["message"], **r["intent"]) for r in rows]
    result = IntentEvaluator.score(details)
    pairs = Counter((d["expected"], d["predicted"]) for d in details if not d["passed"])
    diagnostics = {
        "confusion": [{"expected": e, "predicted": p, "count": n}
                      for (e, p), n in pairs.most_common()],
        "per_class": result["per_class"],
    }
    metrics = {k: result[k] for k in ("total", "correct", "accuracy", "macro_f1")}
    if not rows:
        metrics.update(accuracy=None, macro_f1=None)
    return metrics, diagnostics


def _refresh_answers(report):
    scores = Counter(r["answer"]["score"] for r in report["results"] if "answer" in r)
    total = report["scope_counts"]["answer"]
    pending = scores["pending"]
    reviewed = sum(scores.values()) - pending
    # 重排回退仍可能生成整套答案，允许复核算分，保留 partial 防止更新基线。
    complete = reviewed == total and (
        report["status"] != "partial" or report.get("stop_reason") == "rerank_fallback"
    )
    report["metrics"]["answer"] = {
        "total": total, "reviewed": reviewed, "pending": pending,
        "correct": scores["correct"], "partial": scores["partial"], "wrong": scores["wrong"],
        "accuracy": _ratio(scores["correct"], total) if complete else None,
    }
    if report["status"] != "partial":
        report["status"] = "complete" if complete else "pending_review"


def apply_reviews(report: dict, reviews: list[Review]) -> None:
    targets = {r["case_id"]: r for r in report["results"] if "answer" in r}
    seen = set()
    if not reviews:
        raise ValueError("缺少复核记录")
    for review in reviews:
        key = review.case_id
        if key in seen or key not in targets:
            raise ValueError(f"{key} case_id 重复或不存在对应答案")
        row = targets[key]
        if row["answer"]["score"] != "pending":
            raise ValueError(f"{key} case_id 已复核，不能重复判定")
        if review.answer_sha256 != _answer_hash(row["replay"]["answer"]):
            raise ValueError(f"{key} answer_sha256 与答案不匹配")
        seen.add(key)
    for review in reviews:
        _record_review(targets[review.case_id], review)
    _refresh_answers(report)


async def run_special(spec, *, orchestrator, recognizer, tool_manager, progress=None):
    budget = _Budget(spec.max_model_calls)
    if spec.mode == "live" and {"retrieval", "answer", "experiment"}.intersection(spec.scopes) and hasattr(tool_manager, "fork"):
        # 专项使用独立工具缓存、统计和熔断器，避免干扰后续综合对话。
        tool_manager = tool_manager.fork()
    results, metrics, diagnostics = [], {}, {}
    report = dict(**plan_special(spec), dataset_version=spec.dataset_version, mode=spec.mode,
                  status="complete", results=results, metrics=metrics, diagnostics=diagnostics)
    if progress:
        progress(0, len(spec.cases))
    for case in spec.cases:
        scopes = case.scopes or spec.scopes
        if budget.used + _calls(spec, case) > budget.limit:
            report.update(status="partial", stop_reason="budget", stopped_case_id=case.case_id)
            break
        replay = case.replay
        if spec.mode == "live":
            try:
                replay = await _live(case, scopes, orchestrator, recognizer, tool_manager, budget)
            except _StageFailure as exc:
                report.update(status="partial", stop_reason="execution_error",
                              failed_stage=str(exc), stopped_case_id=case.case_id)
                break
            except Exception as exc:
                report.update(status="partial", stop_reason="execution_error",
                              error_type=type(exc).__name__, stopped_case_id=case.case_id)
                break
        results.append(_score_case(case, scopes, replay))
        if progress:
            progress(len(results), len(spec.cases))
    report.update(completed=len(results), model_calls=budget.used)
    if spec.mode == "live":
        fallbacks = [r["case_id"] for r in results
                     if r.get("replay", {}).get("diagnostics", {}).get("rerank", {}).get("status") == "fallback"]
        if fallbacks:
            # 保留已生成的答案与复核入口，降级执行不得覆盖有效基线。
            diagnostics["rerank_fallback_case_ids"] = fallbacks
            if report["status"] == "complete":
                report.update(status="partial", stop_reason="rerank_fallback", failed_stage="rerank")
    for scope in spec.scopes:
        rows = [row for row in results if scope in row]
        if scope in ROUTES:
            metrics[scope], diagnostics[scope] = _route_summary(rows, scope)
        elif scope == "intent":
            metrics[scope], diagnostics[scope] = _intent_summary(rows)
        elif scope == "retrieval":
            metrics[scope], diagnostics[scope] = ranking.retrieval_summary(rows)
        elif scope == "experiment":
            metrics[scope], diagnostics[scope] = ranking.experiment_summary(rows)
            if metrics[scope]["failed"] and report["status"] == "complete":
                report.update(status="partial", stop_reason="execution_error", failed_stage="experiment")
        elif scope == "answer":
            _refresh_answers(report)
    return report
