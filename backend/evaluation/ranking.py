"""检索与对照实验共用同一套 Top-5 原文匹配规则。"""
import asyncio
import re
import time


def normalize(text):
    return re.sub(r"[\s*`]", "", text).lower()


def evidence(groups, items):
    """组内原文可由不同片段覆盖，MRR 则以首条完整包含任一原文的片段为准。"""
    if not groups:
        return None
    texts = [normalize(item["content"]) for item in items[:5]]
    ranks = [
        [next((i for i, text in enumerate(texts, 1) if span in text), None)
         for span in map(normalize, group)]
        for group in groups
    ]
    hits = [all(group) for group in ranks]
    first = min((r for group in ranks for r in group if r), default=None)
    return dict(groups=len(hits), hits=sum(hits), group_hits=hits, span_ranks=ranks,
                recall_at_5=sum(hits) / len(hits), hit_at_5=any(hits),
                all_evidence_at_5=all(hits), mrr_at_5=1 / first if first else 0.0)


def valid_ranking(replay):
    diagnostics = replay.get("diagnostics", {})
    if not isinstance(diagnostics, dict) or not isinstance(diagnostics.get("rerank", {}), dict):
        return False
    status = diagnostics.get("rerank", {}).get("status", "unknown")
    if status not in ("unknown", "skipped", "fallback", "applied"):
        return False
    candidates = replay.get("candidates")
    if candidates is None:
        return "rerank_order" not in replay and "candidates" not in replay
    if not isinstance(candidates, list) or not all(
        isinstance(item, dict) and isinstance(item.get("content"), str) and item["content"].strip()
        for item in candidates
    ):
        return False
    chunks = replay["chunks"][:5]
    if len(chunks) != min(5, len(candidates)):
        return False
    order = replay.get("rerank_order")
    if status in ("skipped", "fallback"):
        original = list(range(len(candidates)))
        if order is not None and order != original:
            return False
        order = original if order is None else order
    if order is not None:
        if (not isinstance(order, list) or not all(type(i) is int for i in order)
                or sorted(order) != list(range(len(candidates)))):
            return False
        candidates = [candidates[i] for i in order[:5]]
    # 允许旧记录省略完整顺序，但最终片段必须来自同一批候选。
    remaining = list(candidates)
    for item in chunks:
        match = next((i for i, row in enumerate(remaining)
                      if item.get("chunk_id") == row.get("chunk_id")
                      and item["content"] == row["content"]), None)
        if match is None or (order is not None and match != 0):
            return False
        remaining.pop(match)
    return True


def retrieval_detail(groups, replay):
    current = evidence(groups, replay["chunks"])
    before = evidence(groups, replay["candidates"]) if "candidates" in replay else None
    status = replay.get("diagnostics", {}).get("rerank", {}).get("status", "unknown")
    lost, gained = [], []
    if before:
        for i, (a, b) in enumerate(zip(before["group_hits"], current["group_hits"]), 1):
            if a != b:
                (lost if a else gained).append(i)
    issue = None
    if current and not before:
        issue = "缺少对照数据"
    elif lost:
        issue = "重排后丢失证据组"
    elif current and not current["all_evidence_at_5"]:
        issue = "前五条未覆盖全部依据"
    return {
        **(current or {}), "evidence_groups": groups, "before": before, "rerank_status": status,
        "ranking_issue": issue, "lost_groups": lost, "gained_groups": gained,
        "score": current and [current["group_hits"], current["mrr_at_5"]],
    }


MEASURES = ("recall_at_5", "hit_at_5", "all_evidence_at_5", "mrr_at_5")


def averages(rows):
    return {key: sum(d[key] for d in rows) / len(rows) if rows else None for key in MEASURES}


def retrieval_summary(rows):
    details = [r["retrieval"] for r in rows if r["retrieval"]["score"] is not None]
    paired = [d for d in details if d["before"] is not None]
    diagnostics = {
        "lost_evidence_case_ids": [r["case_id"] for r in rows if r["retrieval"]["lost_groups"]],
        "gained_evidence_case_ids": [r["case_id"] for r in rows if r["retrieval"]["gained_groups"]],
        "missing_candidate_case_ids": [r["case_id"] for r in rows if "candidates" not in r["replay"]
                                       and r["retrieval"]["score"] is not None],
        "fallback_case_ids": [r["case_id"] for r in rows if r["retrieval"]["rerank_status"] == "fallback"],
    }
    metrics = {
        "total": len(details), "excluded": len(rows) - len(details), **averages(details),
        "paired_total": len(paired), "missing_candidates": len(details) - len(paired),
        "rerank_fallbacks": len(diagnostics["fallback_case_ids"]),
        "hit_count": sum(d["hit_at_5"] for d in details),
        "all_evidence_count": sum(d["all_evidence_at_5"] for d in details),
    }
    before, after = averages([d["before"] for d in paired]), averages(paired)
    for key in MEASURES:
        metrics[f"before_{key}"] = before[key]
        metrics[f"after_{key}"] = after[key]
        metrics[f"delta_{key}"] = after[key] - before[key] if paired else None
    return metrics, diagnostics


GROUPS = ("vector", "bm25", "hybrid", "rewrite", "rerank")
COSTS = ("elapsed_ms", "model_calls", "input_tokens", "output_tokens", "unknown_usage_calls")


def _group(case, chunks, elapsed, calls=0, info=None):
    info = info or {}
    top = chunks[:5]
    usage_missing = any(info.get(k) is None for k in ("input_tokens", "output_tokens"))
    return dict(**evidence(case.evidence_groups, top), chunks=top,
                status=info.get("status", "ok"), elapsed_ms=elapsed, model_calls=calls,
                input_tokens=info.get("input_tokens") or 0, output_tokens=info.get("output_tokens") or 0,
                unknown_usage_calls=calls if usage_missing else 0)


async def experiment(case, manager, budget):
    """前三组共用原问题召回。改写只查新增问题，重排只使用改写组的候选。"""
    from tooling.tool_manager import MCPToolManager, RERANK_PREVIEW_LIMITS, ToolResult

    groups, failures = {}, []
    result = dict(groups=groups, evidence_groups=case.evidence_groups, failures=failures)
    start = time.perf_counter()
    initial = budget.used
    stage, stage_start, stage_calls = "retrieval", start, initial
    try:
        tool = manager._tools["knowledge_search"]
        kb = tool.handler.__self__
        variants = await asyncio.wait_for(kb.search_variants_async(case.message, top_k=10),
                                          timeout=getattr(tool, "timeout_s", 30))
        for name in GROUPS[:3]:
            groups[name] = _group(case, variants[name], variants["timings_ms"][name])
        stage, stage_start, stage_calls = "rewrite", time.perf_counter(), budget.used
        queries, info = await manager._rewrite_with_diagnostics(case.message, n=3)
        result["queries"] = list(dict.fromkeys([case.message, *queries]))
        original = ToolResult(success=True, data=variants["hybrid"], tool_name="knowledge_search")
        extra = await asyncio.gather(*(
            manager.call("knowledge_search", {"query": q, "top_k": 10}, use_cache=False)
            for q in result["queries"][1:]
        ), return_exceptions=True)
        for i, item in enumerate(extra, 1):
            if not isinstance(item, ToolResult) or not item.success:
                failures.append(dict(stage=stage, reason="query_failed", query_index=i))
        candidates = MCPToolManager.merge_search_results([original, *extra], 5)
        result["candidates"] = candidates
        groups[stage] = _group(case, candidates, (time.perf_counter() - stage_start) * 1000,
                               budget.used - stage_calls, info)
        if info["status"] == "fallback":
            failures.append(dict(stage=stage, reason="fallback", error_type=info.get("_error_type")))
        stage, stage_start, stage_calls = "rerank", time.perf_counter(), budget.used
        ranked, info = await manager._rerank_with_diagnostics(case.message, candidates, 5)
        result["rerank_order"] = info.get("_candidate_indices", list(range(len(candidates))))
        if info["status"] != "skipped":
            result["rerank_preview_limits"] = dict(RERANK_PREVIEW_LIMITS)
        groups[stage] = _group(case, ranked, (time.perf_counter() - stage_start) * 1000,
                               budget.used - stage_calls, info)
        if info["status"] == "fallback":
            failures.append(dict(stage=stage, reason="fallback", error_type=info.get("_error_type")))
    except Exception as exc:
        failures.append(dict(stage=stage, reason=type(exc).__name__,
                             elapsed_ms=(time.perf_counter() - stage_start) * 1000,
                             model_calls=budget.used - stage_calls))
    result["elapsed_ms"] = (time.perf_counter() - start) * 1000
    result["model_calls"] = budget.used - initial
    for key in ("input_tokens", "output_tokens", "unknown_usage_calls"):
        result[key] = sum(row[key] for row in groups.values())
    result["unknown_usage_calls"] += result["model_calls"] - sum(d["model_calls"] for d in groups.values())
    result["score"] = {name: [g["group_hits"], g["mrr_at_5"]] for name, g in groups.items()}
    return result


def _comparison(rows, left, right):
    pairs = [(r["case_id"], r["experiment"]["groups"][left], r["experiment"]["groups"][right])
             for r in rows]
    changes = {key: [b[key] - a[key] for _, a, b in pairs] for key in MEASURES}
    return {
        "from": left, "to": right, "total": len(pairs),
        "deltas": {key: sum(values) / len(values) if values else None for key, values in changes.items()},
        "improved_case_ids": [cid for cid, a, b in pairs if b["recall_at_5"] > a["recall_at_5"]],
        "regressed_case_ids": [cid for cid, a, b in pairs if b["recall_at_5"] < a["recall_at_5"]],
        "case_deltas": {cid: {key: b[key] - a[key] for key in MEASURES} for cid, a, b in pairs},
    }


def experiment_summary(rows):
    """耗时与调用按实际执行步骤累加；仅全部成功的同一批题参与各组对比。"""
    done = [r for r in rows if not r["experiment"]["failures"]]
    metrics = dict(total=len(rows), paired_total=len(done), failed=len(rows) - len(done))
    metrics.update({key: sum(r["experiment"][key] for r in rows) for key in COSTS})
    diagnostics = {
        "top_k": 5, "cost_basis": "各步骤新增消耗，失败调用计入总量",
        "groups": {}, "comparisons": [], "failures": [
            dict(case_id=r["case_id"], **failure) for r in rows for failure in r["experiment"]["failures"]
        ],
    }
    for name in GROUPS:
        values = averages([r["experiment"]["groups"][name] for r in done])
        metrics.update({f"{name}_{key}": value for key, value in values.items()})
        costs = {key: sum(r["experiment"]["groups"].get(name, {}).get(key, 0) for r in rows)
                 for key in COSTS}
        config = dict(method=name if name in ("vector", "bm25") else "hybrid",
                      rewrite=name in ("rewrite", "rerank"), rerank=name == "rerank", top_k=5)
        diagnostics["groups"][name] = dict(total=len(done), config=config, **values, **costs)
    for left, right in (("vector", "bm25"), ("vector", "hybrid"), ("bm25", "hybrid"),
                        ("hybrid", "rewrite"), ("rewrite", "rerank"), ("bm25", "rerank")):
        diagnostics["comparisons"].append(_comparison(done, left, right))
    return metrics, diagnostics

