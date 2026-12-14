"""知识工具执行、超时、熔断、缓存及查询改写与结果重排。"""
import asyncio
import copy
import hashlib
import inspect
import json
import logging
import os
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple

from anthropic import AsyncAnthropic

from core.llm_utils import extract_text_content, parse_json_response, response_metadata, short_task_options
from tooling.retrieval import fuse_rankings

logger = logging.getLogger(__name__)

_retrieval_records = ContextVar("retrieval_records", default=None)
RERANK_PREVIEW_LIMITS = {"title": 120, "source": 180, "content": 900}


@contextmanager
def capture_retrieval():
    """记录当前异步调用的检索过程，不把候选注入工具返回给角色的消息。"""
    records = []
    token = _retrieval_records.set(records)
    try:
        yield records
    finally:
        _retrieval_records.reset(token)


# ── 数据结构 ──────────────────────────────────────────────────────────────────

class CircuitState(Enum):
    CLOSED    = "closed"     # 正常
    OPEN      = "open"       # 熔断，拒绝请求
    HALF_OPEN = "half_open"  # 探测恢复


@dataclass
class ToolResult:
    success:        bool
    data:           Any
    tool_name:      str
    error:          Optional[str] = None
    cached:         bool = False
    latency_ms:     float = 0.0
    diagnostics: Dict[str, Any] = field(default_factory=dict)
    reranked:       bool = False   # 是否经过重排


@dataclass
class ToolStats:
    """工具运行时统计，供 Monitor 读取。"""
    total:              int = 0
    success:            int = 0
    failed:             int = 0
    total_latency_ms:   float = 0.0
    consecutive_fails:  int = 0

    @property
    def success_rate(self) -> float:
        return self.success / self.total if self.total else 1.0

    @property
    def avg_latency_ms(self) -> float:
        return self.total_latency_ms / self.total if self.total else 0.0


# ── 熔断器 ────────────────────────────────────────────────────────────────────

class CircuitBreaker:
    """
    三态熔断器：CLOSED → OPEN → HALF_OPEN → CLOSED

    连续失败 failure_threshold 次后打开；
    打开 recovery_s 秒后进入 HALF_OPEN 探测；
    探测成功则关闭，失败则重新打开。
    """

    def __init__(self, failure_threshold: int = 5, recovery_s: float = 60.0):
        self.threshold   = failure_threshold
        self.recovery_s  = recovery_s
        self.state       = CircuitState.CLOSED
        self.generation = 0
        self.fail_count  = 0
        self.opened_at:  Optional[float] = None

    def allow(self) -> bool:
        if self.state == CircuitState.CLOSED:
            return True
        if self.state == CircuitState.OPEN:
            if time.monotonic() - self.opened_at >= self.recovery_s:  # type: ignore
                self.generation += 1
                self.state = CircuitState.HALF_OPEN
                return True
            return False
        return False  # 唯一探测尚未结束，其他请求走降级

    def record_success(self, generation=None) -> None:
        if generation is not None and generation != self.generation:
            return
        self.fail_count = 0
        self.state = CircuitState.CLOSED

    def record_failure(self, generation=None) -> None:
        if generation is not None and generation != self.generation:
            return
        self.fail_count += 1
        if self.state == CircuitState.HALF_OPEN or self.fail_count >= self.threshold:
            self.generation += 1
            self.state     = CircuitState.OPEN
            self.opened_at = time.monotonic()
            logger.warning(f"熔断器打开（连续失败 {self.fail_count} 次）")


# ── 工具定义 ──────────────────────────────────────────────────────────────────

@dataclass
class Tool:
    name:        str
    description: str
    handler:     Callable                    # async (params, context) -> Any
    schema:      Dict[str, Any]              # JSON Schema
    cache_ttl:   float = 0.0                 # 0 = 不缓存
    timeout_s:   float = 30.0
    supports_rerank: bool = False            # 是否支持结果重排
    fallback:    Optional[Callable] = None    # sync/async (params, context, error) -> Any

    # 运行时状态（不参与构造）
    stats:   ToolStats    = field(default_factory=ToolStats, init=False)
    breaker: CircuitBreaker = field(default_factory=CircuitBreaker, init=False)


# ── MCP 工具管理器 ────────────────────────────────────────────────────────────

class MCPToolManager:
    """
    MCP 工具调用框架。

    核心优化链路（针对检索类工具）：
      用户查询 → 查询改写（多角度子查询）→ 并行召回 → 结果重排 → 返回 Top-K
    """

    def __init__(self, api_key: str, base_url: Optional[str] = None, model: str = "claude-3-5-sonnet-20241022"):
        kwargs: Dict[str, Any] = {"api_key": api_key}
        if base_url:
            kwargs["base_url"] = base_url
        self._client = AsyncAnthropic(**kwargs)
        self._model  = model
        self._tools: Dict[str, Tool] = {}
        self._cache_versions: Dict[str, int] = {}
        self._cache: Dict[str, tuple] = {}   # key → (result, expire_at, reranked)

    def fork(self):
        """共享只读依赖和 HTTP 客户端，隔离工具统计、熔断和缓存。"""
        other = object.__new__(type(self))
        other._client, other._model = self._client, self._model
        other._cache, other._cache_versions = {}, {}
        other._tools = {name: replace(tool) for name, tool in self._tools.items()}
        return other

    # ── 注册 / 注销 ───────────────────────────────────────────────────────────

    def register(self, tool: Tool) -> None:
        self.invalidate_cache(tool.name)
        self._tools[tool.name] = tool
        logger.info(f"注册工具: {tool.name}")

    def unregister(self, name: str) -> None:
        self._tools.pop(name, None)
        self.invalidate_cache(name)

    # ── 核心调用 ──────────────────────────────────────────────────────────────

    async def call(
        self,
        name: str,
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
        *,
        use_cache: bool = True,
        rerank_top_k: int = 0,          # >0 时对结果重排，取 Top-K
    ) -> ToolResult:
        """
        调用工具，完整执行链：
          缓存检查 → 熔断检查 → 参数校验 → 执行（含超时）→ 可选重排 → 缓存写入
        """
        tool = self._tools.get(name)
        if not tool:
            return ToolResult(success=False, data=None, tool_name=name, error=f"工具不存在: {name}")

        try:
            self._validate_params(tool, params)
        except ValueError as ex:
            # 用户参数错误不应使健康的外部服务被熔断。
            return ToolResult(success=False, data=None, tool_name=name, error=str(ex))
        cache_version = self._cache_versions.get(name, 0)
        cache_rerank_top_k = rerank_top_k if rerank_top_k > 0 and tool.supports_rerank else 0

        # 缓存命中
        if use_cache and tool.cache_ttl > 0:
            cached = self._get_cache(name, params, cache_rerank_top_k, context)
            if cached is not None:
                cached_data, cached_reranked = cached
                tool.stats.total += 1
                tool.stats.success += 1
                return ToolResult(
                    success=True,
                    data=cached_data,
                    tool_name=name,
                    cached=True,
                    reranked=cached_reranked,
                )

        # 熔断检查
        if not tool.breaker.allow():
            error = f"工具熔断中: {name}，请稍后重试"
            return await self._fallback_result(tool, params, context, error)

        generation = tool.breaker.generation
        t0 = time.monotonic()
        tool.stats.total += 1
        try:
            data = await asyncio.wait_for(self._run_handler(tool, params, context), timeout=tool.timeout_s)
            latency = (time.monotonic() - t0) * 1000

            # 重排（针对返回列表的检索工具）
            reranked = False
            if rerank_top_k > 0 and tool.supports_rerank and isinstance(data, list):
                query = params.get("query", "")
                data, rank_info = await self._rerank_with_diagnostics(query, data, rerank_top_k)
                reranked = rank_info["status"] == "applied"

            latency = (time.monotonic() - t0) * 1000
            tool.stats.success += 1
            tool.stats.consecutive_fails = 0
            tool.stats.total_latency_ms += latency
            tool.breaker.record_success(generation)

            # 写缓存：缓存最终返回结果，避免下次命中未重排的原始结果。
            if use_cache and tool.cache_ttl > 0 and cache_version == self._cache_versions.get(name, 0):
                self._set_cache(name, params, data, tool.cache_ttl, cache_rerank_top_k, reranked, context)

            return ToolResult(success=True, data=data, tool_name=name,
                              latency_ms=latency, reranked=reranked)

        except asyncio.CancelledError:
            if tool.breaker.state == CircuitState.HALF_OPEN:
                tool.breaker.record_failure(generation)
            raise
        except asyncio.TimeoutError:
            tool.stats.failed += 1
            tool.stats.consecutive_fails += 1
            tool.breaker.record_failure(generation)
            logger.error(f"工具超时: {name} ({tool.timeout_s}s)")
            return await self._fallback_result(tool, params, context, "执行超时")

        except Exception as ex:
            tool.stats.failed += 1
            tool.stats.consecutive_fails += 1
            tool.breaker.record_failure(generation)
            logger.error(f"工具异常: {name} — {ex}")
            return await self._fallback_result(tool, params, context, str(ex))

    async def _fallback_result(
        self,
        tool: Tool,
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]],
        error: str,
    ) -> ToolResult:
        """工具不可用时返回降级结果，而不是把空错误直接暴露给调用方。"""
        if tool.fallback is None:
            return ToolResult(success=False, data=None, tool_name=tool.name, error=error)
        try:
            data = tool.fallback(params, context, error)
            if asyncio.iscoroutine(data):
                data = await data
            return ToolResult(
                success=False,
                data=data,
                tool_name=tool.name,
                error=error,
            )
        except Exception as ex:
            logger.error(f"工具降级失败: {tool.name} — {ex}")
            return ToolResult(success=False, data=None, tool_name=tool.name, error=f"{error}; fallback失败: {ex}")

    async def _run_handler(
        self,
        tool: Tool,
        params: Dict[str, Any],
        context: Optional[Dict[str, Any]],
    ) -> Any:
        """
        执行工具 handler。

        优先支持 async handler；如果历史工具仍是同步函数，则放入线程池执行，
        避免阻塞事件循环。
        """
        if inspect.iscoroutinefunction(tool.handler):
            return await tool.handler(params, context)
        result = await asyncio.to_thread(tool.handler, params, context)
        if inspect.isawaitable(result):
            return await result
        return result

    # ── 查询改写（解决召回不全）────────────────────────────────────────────────

    async def rewrite_query(self, query: str, n: int = 3) -> List[str]:
        queries, _ = await self._rewrite_with_diagnostics(query, n)
        return queries

    async def search_with_rewrite(
        self,
        tool_name: str,
        query: str,
        top_k: int = 5,
        context: Optional[Dict[str, Any]] = None,
    ) -> ToolResult:
        """
        查询改写 → 并行召回 → 融合去重 → 重排 → Top-K。
        """
        # 1. 查询改写：生成多角度子查询
        top_k = max(1, min(int(top_k), 20))
        sub_queries, rewrite_info = await self._rewrite_with_diagnostics(query, n=3)
        logger.info(f"查询改写: {query!r} → {sub_queries}")

        # 2. 并行召回：所有子查询同时检索
        recall_k = min(max(top_k * 2, 10), 20)
        tasks = [
            self.call(tool_name, {"query": q, "top_k": recall_k}, context, use_cache=True)
            for q in sub_queries
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # 3. 同一片段不同召回分数仍是同一证据。
        merged = self.merge_search_results(results, top_k)
        if not merged:
            # 普通调用仍按原约定返回无结果；评测需区分正常零召回和工具故障。
            empty_result = bool(results) and all(
                isinstance(r, ToolResult) and r.success and r.data == [] for r in results)
            result = ToolResult(success=False, data=[], tool_name=tool_name, error="所有子查询均无有效结果",
                                diagnostics={"rewrite": rewrite_info, "rerank": {"status": "skipped"},
                                             "empty_result": empty_result})
        else:
            # 4. 重排：用 LLM 对合并结果按相关性打分，取 Top-K
            reranked, rank_info = await self._rerank_with_diagnostics(query, merged, top_k)
            result = ToolResult(success=True, data=reranked, tool_name=tool_name,
                                reranked=rank_info["status"] == "applied",
                                diagnostics={"rewrite": rewrite_info, "rerank": rank_info})
        records = _retrieval_records.get()
        if records is not None:
            order = result.diagnostics["rerank"].pop("_candidate_indices", list(range(len(merged))))
            details = copy.deepcopy(result.diagnostics)
            for stage in ("rewrite", "rerank"):
                details[stage].pop("error", None)
                failure = result.diagnostics[stage].pop("_error_type", None)
                if failure:
                    details[stage]["error_type"] = details[stage].pop("_error_type")
            if details["rerank"]["status"] != "skipped":
                details["rerank"]["preview_limits"] = dict(RERANK_PREVIEW_LIMITS)
            records.append(dict(tool_name=tool_name, query=query, top_k=top_k, queries=sub_queries,
                                candidates=merged, rerank_order=order, chunks=result.data,
                                diagnostics=details, success=result.success))
        return result

    @staticmethod
    def merge_search_results(results, top_k):
        """合并同一轮的原问题和改写问题召回结果，供检索与对照实验共用。"""
        seen, merged, rankings = set(), [], []
        for r in results:
            if isinstance(r, ToolResult) and r.success and isinstance(r.data, list):
                ranking = []
                for item in r.data:
                    if isinstance(item, dict) and item.get("fallback"):
                        continue
                    key = item.get("chunk_id") if isinstance(item, dict) else None
                    key = key or hashlib.md5(str(item).encode()).hexdigest()
                    if isinstance(item, dict) and item.get("chunk_id"):
                        ranking.append(item)
                    if key not in seen:
                        seen.add(key)
                        merged.append(item)
                if ranking:
                    rankings.append(ranking)

        # 限制模型输入，同时避免原查询的结果在拼接顺序上独占前排。
        if rankings and all(isinstance(item, dict) and item.get("chunk_id") for item in merged):
            merged = fuse_rankings(rankings, max(24, top_k))

        return merged

    # ── 结果重排（解决召回不好）──────────────────────────────────────────────

    async def _rerank(self, query: str, items: List[Any], top_k: int) -> List[Any]:
        ranked, _ = await self._rerank_with_diagnostics(query, items, top_k)
        return ranked

    async def _rerank_with_status(self, query, items, top_k):
        data, info = await self._rerank_with_diagnostics(query, items, top_k)
        return data, info["status"] == "applied"

    # ── 缓存 ──────────────────────────────────────────────────────────────────

    def _cache_key(self, name: str, params: Dict, rerank_top_k: int = 0, context: Optional[Dict] = None) -> str:
        payload = {"params": params, "rerank_top_k": rerank_top_k, "context": context or {},
                   "version": self._cache_versions.get(name, 0)}
        return f"{name}:{hashlib.md5(json.dumps(payload, sort_keys=True).encode()).hexdigest()}"

    def _get_cache(self, name: str, params: Dict, rerank_top_k: int = 0, context: Optional[Dict] = None) -> Optional[Tuple[Any, bool]]:
        key = self._cache_key(name, params, rerank_top_k, context)
        if key in self._cache:
            data, expire_at, reranked = self._cache[key]
            if time.monotonic() < expire_at:
                return copy.deepcopy(data), reranked
            del self._cache[key]
        return None

    def _set_cache(
        self,
        name: str,
        params: Dict,
        data: Any,
        ttl: float,
        rerank_top_k: int = 0,
        reranked: bool = False,
        context: Optional[Dict] = None,
    ) -> None:
        if len(self._cache) >= 5000:
            # 清掉最旧的 1/4
            for k in list(self._cache)[:1250]:
                del self._cache[k]
        self._cache[self._cache_key(name, params, rerank_top_k, context)] = (copy.deepcopy(data), time.monotonic() + ttl, reranked)

    def invalidate_cache(self, name: str) -> None:
        """失效工具缓存；版本号阻止更新前的在途请求重新写入旧结果。"""
        if not hasattr(self, "_cache_versions"):
            self._cache_versions = {}
        self._cache_versions[name] = self._cache_versions.get(name, 0) + 1
        for key in list(self._cache):
            if key.startswith(f"{name}:"):
                del self._cache[key]

    # ── 参数校验 ──────────────────────────────────────────────────────────────

    _TYPE_MAP = {"string": str, "number": (int, float), "integer": int, "boolean": bool, "array": list, "object": dict}

    def _validate_params(self, tool: Tool, params: Dict[str, Any]) -> None:
        """按完整 JSON Schema 校验参数，不合法时抛出 ValueError。"""
        from jsonschema import validators, ValidationError
        validator = validators.validator_for(tool.schema)(tool.schema)
        try:
            validator.validate(params)
        except ValidationError as ex:
            path = ".".join(str(p) for p in ex.absolute_path) or "参数"
            raise ValueError(f"工具 {tool.name} 的 {path} 未通过 JSON Schema 校验（{ex.validator}）") from None

    @staticmethod
    def _clean_text(value: Any) -> str:
        """移除 Unicode 代理字符，避免 LLM 请求编码失败。"""
        if value is None:
            return ""
        if not isinstance(value, str):
            value = str(value)
        return value.encode("utf-8", errors="ignore").decode("utf-8")

    # ── 统计 ──────────────────────────────────────────────────────────────────

    def get_stats(self) -> Dict[str, Any]:
        return {
            name: {
                "total": t.stats.total,
                "success_rate": round(t.stats.success_rate, 3),
                "avg_latency_ms": round(t.stats.avg_latency_ms, 1),
                "consecutive_fails": t.stats.consecutive_fails,
                "circuit_state": t.breaker.state.value,
            }
            for name, t in self._tools.items()
        }


    async def _rewrite_with_diagnostics(self, query: str, n: int = 3) -> Tuple[List[str], Dict[str, Any]]:
        """
        用 LLM 将原始查询改写为 n 个不同角度的子查询。

        复合问题允许按子问题拆分，原问题始终参与召回。

        示例：
          原始: "项目访问申请"
          改写: ["如何申请项目read权限", "项目申请提交与授权生效的区别"]
        """
        prompt = f"""将以下用户查询改写为 {n} 个不同角度的搜索子查询，用于检索知识库。
要求：不增加或更换操作目标，不改变否定条件、权限范围和事实。
复合问题可以拆成分别检索的子问题；每条只需保留该子问题相关的对象ID、接口路径、scope及错误码，不能编造或替换这些值。
“创建项目”不能替换成“创建工作空间”，不补造功能或菜单。只返回JSON字符串数组。
原始查询: "{query}"
返回 JSON 数组，例如: ["子查询1", "子查询2", "子查询3"]"""
        prompt = self._clean_text(prompt)
        info: Dict[str, Any] = {"status": "fallback"}
        try:
            resp = await asyncio.wait_for(self._client.messages.create(
                model=self._model, max_tokens=256, temperature=0.3,
                messages=[{"role": "user", "content": prompt}],
                **short_task_options(self._client, self._model),
            ), timeout=8)
            info.update(response_metadata(resp))
            queries = parse_json_response(resp, list)
            if not queries or not all(isinstance(q, str) and q.strip() for q in queries):
                raise ValueError("invalid_query_array")
            anchors = self._query_anchors(query)
            valid = []
            for candidate in queries[:n]:
                candidate = candidate.strip()[:2000]
                candidate_anchors = self._query_anchors(candidate)
                # 允许原锚点的子集，禁止新值；带锚点的原问题不能变成无条件泛问。
                if not (candidate_anchors - anchors) and (not anchors or candidate_anchors):
                    valid.append(candidate)
            info["rejected_queries"] = len(queries[:n]) - len(valid)
            queries = valid
            if "创建项目" in query.replace(" ", ""):
                queries = [q for q in queries if "创建项目" in q.replace(" ", "") or "创建工作空间" not in q.replace(" ", "")]
            # 原始查询也保留，去重
            info["status"] = "applied" if any(q != query for q in queries) else "unchanged"
            return list(dict.fromkeys([query] + queries)), info
        except Exception as ex:
            logger.warning(f"查询改写失败，使用原始查询: {ex}")
            info["error"] = str(ex)
            if _retrieval_records.get() is not None:
                info["_error_type"] = type(ex).__name__
            return [query], info

    @staticmethod
    def _query_anchors(query):
        pattern = (r"[A-Za-z][A-Za-z0-9_]*:[A-Za-z][A-Za-z0-9_]*|"
                   r"\b(?:RATE_LIMITED|QUOTA_EXCEEDED)\b|"
                   r"(?<![A-Za-z0-9])[45]\d{2}(?![A-Za-z0-9])|"
                   r"(?:proj|ws)_[A-Za-z0-9_-]+|/sandbox/[A-Za-z0-9_./{}?=&%-]+")
        return {match.lower() for match in re.findall(pattern, query, re.I)}


    async def _rerank_with_diagnostics(self, query: str, items: List[Any], top_k: int) -> Tuple[List[Any], Dict[str, Any]]:
        """
        用 LLM 对召回结果重新打分排序。

        保留有效的部分排序，缺失项按召回顺序补齐，并记录完整性。
        """
        if len(items) <= top_k:
            return items, {"status": "skipped"}

        # 正文单独取预算，避免哈希、分数等元数据挤掉真正的证据。
        previews = [
            {key: str(item.get(key, ""))[:limit] for key, limit in RERANK_PREVIEW_LIMITS.items()}
            if isinstance(item, dict) else str(item)[:RERANK_PREVIEW_LIMITS["content"]] for item in items
        ]
        items_text = "\n".join(f"{i}. {json.dumps(item, ensure_ascii=False)}"
                               for i, item in enumerate(previews))
        prompt = f"""根据用户查询，对以下检索结果按相关性降序排列，返回索引的 JSON 数组。
优先覆盖问题所需的完整规则、条件、操作入口和参数；复合问题兼顾各子问题，不把示例当成用户事实。
用户查询: "{query}"
检索结果:
{items_text}

返回格式（按相关性降序排列的索引列表）: [最相关的索引, ..., 最不相关的索引]
只返回 JSON 数组，不要其他文字。"""
        prompt = self._clean_text(prompt)
        info: Dict[str, Any] = {"status": "fallback"}
        try:
            resp = await asyncio.wait_for(self._client.messages.create(
                model=self._model, max_tokens=256, temperature=0.0,
                messages=[{"role": "user", "content": prompt}],
                **short_task_options(self._client, self._model),
            ), timeout=8)
            info.update(response_metadata(resp))
            order = parse_json_response(resp, list)
            if not order or not all(type(i) is int and 0 <= i < len(items) for i in order):
                raise ValueError("invalid_rerank_indices")
            unique = list(dict.fromkeys(order))
            info["ranking_complete"] = len(unique) == len(items)
            info["returned_unique_indices"] = len(unique)
            seen = set(unique)
            order = unique + [i for i in range(len(items)) if i not in seen]
            if _retrieval_records.get() is not None:
                info["_candidate_indices"] = order
            info["status"] = "applied"
            return [items[i] for i in order[:top_k]], info
        except Exception as ex:
            logger.warning(f"重排失败，返回原始顺序: {ex}")
            info["error"] = str(ex)
            if _retrieval_records.get() is not None:
                info["_error_type"] = type(ex).__name__
            return items[:top_k], info
