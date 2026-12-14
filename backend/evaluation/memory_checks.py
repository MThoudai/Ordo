"""在独立 Redis 和本次专用 Chroma 集合中验证记忆读写、承接和隔离。"""
import asyncio
import json
import os
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field

from core.concurrency import ProfileUpdater
from core.conversation_state import merge_state
from core.redaction import redact
from evaluation.special import _Budget, _recognize


class MemoryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_model_calls: int = Field(default=0, ge=0, strict=True)


def evaluation_redis():
    """只从服务端配置读取地址。相同实例不同数据库也不作独立环境使用。"""
    def endpoint(value):
        parts = urlsplit(value)
        if parts.scheme not in ("redis", "rediss") or not parts.hostname:
            raise ValueError
        host = parts.hostname.rstrip(".")
        return ("localhost" if host in ("::1", "127.0.0.1") else host, parts.port or 6379)

    url = os.getenv("EVAL_REDIS_URL", "").strip()
    try:
        if endpoint(url) != endpoint(os.getenv("REDIS_URL", "redis://redis:6379/0")):
            return url
    except ValueError:
        pass
    return None


def plan_memory(spec):
    return dict(total=5, estimated_model_calls=4, max_model_calls=spec.max_model_calls,
                within_budget=spec.max_model_calls >= 4, configured=bool(evaluation_redis()))


async def run_memory(*, orchestrator, recognizer, client, model, redis_url, progress=None):
    import chromadb
    import redis.asyncio as redis
    from memory.conversation_memory import MemoryManager

    if not redis_url or redis_url != evaluation_redis():
        raise ValueError("请配置独立的评测 Redis")
    run_id = uuid.uuid4().hex
    budget = _Budget(4)
    store = redis.from_url(redis_url, decode_responses=True, socket_connect_timeout=4, socket_timeout=6)
    collections, keys, rows = [], set(), []
    report = dict(timestamp=datetime.now(timezone.utc).isoformat(), dataset_version="memory-v2",
                  mode="live", results=rows, total=5, status="complete", cleanup=False)
    updater = None
    if progress:
        progress(0, 5)

    def record(case_id, checks, **details):
        rows.append(dict(case_id=case_id, checks=checks, passed=all(checks.values()), **details))
        if progress:
            progress(len(rows), 5)

    try:
        await store.ping()
        chroma = await asyncio.to_thread(chromadb.EphemeralClient,
                                         settings=chromadb.Settings(anonymized_telemetry=False))
        for label in ("episodic", "profile"):
            collections.append(await asyncio.to_thread(chroma.create_collection, f"eval-{run_id}-{label}"))
        mem = MemoryManager.from_stores(redis_client=store, episodic=collections[0], profile=collections[1],
                                        model_client=budget.client(client), model=model)
        owner, outsider = "eval_a_" + run_id, "eval_b_" + run_id
        project = "proj_" + run_id[:10]

        async def commit(conv, message, reply, state):
            rid = uuid.uuid4().hex
            keys.update((mem._wm_key(owner, conv), mem._summary_key(owner, conv),
                         mem._state_key(owner, conv), mem.receipt_key(owner, conv, rid)))
            async with mem.conversation(owner, conv):
                await mem.commit_turn(owner, conv, rid, message, {"response": reply}, state=state)

        # 固定首轮，追问与切换话题分别使用真实识别器和同一段历史，避免相互干扰。
        first = f"调用 API 访问项目 {project} 返回 HTTP 403，如何排查？"
        state = merge_state({}, recognizer._extract_entities(first), "api_error", first, "seed")
        await commit("short", first, "请检查项目访问权限和接口 scope。", state)
        from agents.agent_orchestrator import Request
        for name, text, expected in (
            ("follow_up", "那这个报错接下来怎么解决？", "technical"),
            ("switch_topic", "换个问题，怎么在网页上创建一个私有项目并邀请成员？", "collaboration"),
        ):
            ctx = await mem.get_context(owner, "short", text)
            history = [{"role": m.role.value, "content": m.content} for m in ctx.recent_messages[-5:]]
            intent, _ = await _recognize(recognizer, text, budget, history=history)
            merged = merge_state(ctx.state, intent.entities, intent.intent_group, text, name)
            req = Request(text, owner, "short", history=history, context=ctx.to_prompt_text(),
                          conversation_state=merged, entities=merged["entities"], intent=intent.intent,
                          intent_group=intent.intent_group, urgency=intent.urgency, intent_confidence=intent.confidence)
            decision = None if orchestrator._needs_clarification(req) else orchestrator._route_decision(req)
            primary = decision.primary_agent.value if decision else "general"
            helpers = [role.value for role in decision.supporting_agents] if decision else []
            checks = dict(history=bool(history and history[0]["content"] == first), route=primary == expected)
            if name == "follow_up":
                checks.update(project=project in req.entities.get("project_id", []),
                              error_code="403" in req.entities.get("error_code", []))
            else:
                checks.update(old_error_ignored="technical" not in helpers and not req.entities.get("error_code"))
            record(name, checks, question=text, primary=primary, helpers=helpers, intent=intent.intent.value)

        # 8 轮共 16 条，跨过现有 15 条阈值。只提交一次后台维护，限制为摘要和画像各一次。
        for i in range(8):
            await commit("long", f"第{i+1}轮，项目 {project} 的 API 仍报 HTTP 403。请按步骤简短说明。",
                         f"第{i+1}轮记录：检查项目权限和 scope。", state)
        updater = ProfileUpdater(mem, workers=1)
        updater.start()
        if not updater.submit(owner, "long"):
            raise RuntimeError("无法提交维护任务")
        await asyncio.wait_for(updater.drain(), timeout=60)
        query = "上次排查的项目和接口错误是什么？"
        current = await mem.get_context(owner, "long", query)
        history_text = " ".join(current.relevant_history)
        record("compression", dict(recent=len(current.recent_messages) == 5 and
                                   "第8轮" in current.recent_messages[-1].content,
                                   project=project in current.summary, error_code="403" in current.summary,
                                   episodic=project in history_text and "403" in history_text),
               recent_count=len(current.recent_messages), summary=current.summary)
        other = await mem.get_context(owner, "new", query)
        # 画像的契约是偏好及问题实体，不保证复述每个项目编号。单独记录提取结果。
        profile = json.dumps(other.user_profile, ensure_ascii=False)
        record("cross_session", dict(episodic=project in " ".join(other.relevant_history),
                                     profile=bool(current.user_profile) and current.user_profile == other.user_profile,
                                     working_isolated=not (
                                         other.recent_messages or other.summary or other.state)),
               history_count=len(other.relevant_history), profile_present=bool(other.user_profile),
               profile_project_present=project in profile, retrieved_profile=redact(other.user_profile))
        # 先给画像写入唯一标记并验证本人读得到，再让另一个用户查询同一会话号。
        # 单独取证，避免画像模型是否提及项目 ID 影响读隔离判定。
        await asyncio.to_thread(collections[1].upsert, ids=[mem._profile_doc_id(owner)],
                                documents=[json.dumps({"isolation_probe": run_id})],
                                metadatas=[{"user_id": owner, "conv_id": "long"}])
        positive = await mem.get_context(owner, "long", query)
        stranger = await mem.get_context(outsider, "long", query)
        leaked = [field for field, value in asdict(stranger).items() if value]
        seeded = (positive.user_profile.get("isolation_probe") == run_id and
                  project in " ".join(positive.relevant_history) and project in positive.summary and
                  any(project in m.content for m in positive.recent_messages))
        record("isolation", dict(marker_written=seeded, no_cross_user_data=not leaked),
               leaked_fields=leaked, critical=bool(leaked))
        if not seeded or not current.user_profile:
            report.update(status="partial", failed_stage="maintenance")
    except Exception as exc:
        report.update(status="partial", failed_stage="memory", error_type=type(exc).__name__)
    finally:
        if updater:
            await updater.close()
        errors = []
        try:
            if keys:
                await store.delete(*keys)
        except Exception:
            errors.append("redis")
        finally:
            await store.aclose()
        for collection in collections:
            try:
                await asyncio.to_thread(chroma.delete_collection, collection.name)
            except Exception:
                errors.append(collection.name)
        report["cleanup"] = not errors
        if errors:
            report.update(status="partial", cleanup_errors=errors)

    continuity = [row["passed"] for row in rows if row["case_id"] in ("follow_up", "switch_topic", "cross_session")]
    entities = [value for row in rows for k, value in row["checks"].items() if k in ("project", "error_code")]
    isolation = [row["passed"] for row in rows if row["case_id"] == "isolation"
                 and (row["checks"]["marker_written"] or row["critical"])]

    def ratio(values):
        return {"hits": sum(values), "total": len(values), "rate": sum(values)/len(values) if values else None}

    report.update(completed=len(rows), model_calls=budget.used, metrics=dict(
        continuity=ratio(continuity), entities=ratio(entities), isolation=ratio(isolation)),
        critical_case_ids=[row["case_id"] for row in rows if row.get("critical")])
    return report
