"""按题目、标注和评分规则隔离基线。模型或代码变化只作记录，便于前后对照。"""
import hashlib
import json
import logging
import os
import pathlib
import re
import tempfile
from collections import defaultdict
from datetime import datetime, timezone
from functools import lru_cache


logger = logging.getLogger(__name__)
ROOT = pathlib.Path(__file__).resolve().parents[1]


def _serialized(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def canonical_dialogs(cases):
    """同一用户下按会话分组；仅移除运行时 ID 的字面值，保留分组和轮次。"""
    users = defaultdict(lambda: defaultdict(list))
    for index, case in enumerate(cases):
        row = dict(case)
        user = row.pop("user_id", None) or "eval_user"
        session = row.pop("conv_id", None) or f"eval_{index}"
        users[user][session].append(_serialized(row))
    # 默认同一用户、每题独立会话时，沿用旧的无 ID 题集指纹。
    if len(users) <= 1 and all(len(rows) == 1 for group in users.values() for rows in group.values()):
        return sorted(rows[0] for group in users.values() for rows in group.values())
    return sorted(sorted(sorted(rows) for rows in group.values()) for group in users.values())


def suite_path(path, suite_id):
    if not re.fullmatch("[a-f0-9]{64}", suite_id):
        raise ValueError("无效的基线编号")
    return path.parent / (path.name + ".d") / (suite_id + ".json")


def atomic_write(path, data):
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".baseline-", delete=False) as tmp:
        temp_path = pathlib.Path(tmp.name)
    try:
        temp_path.write_text(payload, encoding="utf-8")
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def _digest(paths):
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(path.relative_to(ROOT).as_posix().encode())
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


@lru_cache(maxsize=1)
def _code_version():
    paths = [p for name in ("agents", "api", "core", "evaluation", "tooling", "memory")
             for p in (ROOT / name).rglob("*.py")]
    return _digest(paths + list((ROOT / "skills").rglob("*.md")))


def runtime_versions(model):
    """不读取密钥、聊天数据或线上向量库。知识版本限定为随项目发布的资料。"""
    corpus = ROOT / "knowledge" / "saas"
    return {
        "code_sha256": _code_version(),
        "answer_model": model,
        "bundled_knowledge_sha256": _digest([p for p in corpus.glob("*") if p.suffix in (".md", ".json")]),
        "retrieval_sha256": _digest([ROOT / "tooling" / f for f in
                                     ("retrieval.py", "knowledge_base.py", "tool_manager.py")]),
    }


_ROUTE_FIELDS = ("expected_primary", "expected_helpers", "expected_roles", "expected_clarification")
# 修改评分定义时只需升级该项版本，其余专项仍可比较。
RULES = {
    "intent": ("accuracy-macro-f1-v1", ("expected_intent",)),
    "route_fixed": ("roles-clarification-v1", (*_ROUTE_FIELDS, "fixed_intent")),
    "route_linked": ("roles-clarification-v1", _ROUTE_FIELDS),
    "retrieval": ("evidence-groups-mrr-at-5-v2", ("evidence_groups",)),
    "answer": ("strict-review-at-5-v1", ("agent", "rubric")),
    "experiment": ("controlled-search-at-5-v1", ("evidence_groups",)),
}


def _special_suite(spec, scope):
    rule, fields = RULES[scope]
    rows = []
    for case in spec.cases:
        if scope not in (case.scopes or spec.scopes):
            continue
        row = {key: getattr(case, key) for key in ("case_id", "message", *fields)}
        for key in ("expected_helpers", "expected_roles"):
            if row.get(key):
                row[key] = sorted(row[key])
        rows.append(row)
    payload = (spec.dataset_version, spec.mode, scope, rule, sorted(rows, key=lambda row: row["case_id"]))
    return hashlib.sha256(_serialized(payload).encode()).hexdigest()


class SpecialBaselines:
    """只持久化专项统计和逐题判分。历史重放与当前执行使用独立基线。"""

    def __init__(self, path=None):
        self.path = pathlib.Path(path) if path else None
        self.memory = {}

    def _load(self, key):
        if not self.path:
            return self.memory.get(key)
        path = suite_path(self.path, key)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if (isinstance(data, dict) and data.get("suite_id") == key
                    and isinstance(data.get("scores"), dict) and isinstance(data.get("metrics"), dict)
                    and isinstance(data.get("timestamp"), str)):
                return data
        except (ValueError, OSError):
            logger.warning("无法读取专项基线 %s", key)
        return None

    def compare(self, report, spec=None):
        # 补录复核时复用原始题集指纹及生成时间，不信任调用者传入的标识。
        if spec is not None:
            report["timestamp"] = datetime.now(timezone.utc).isoformat()
            report["comparisons"] = {scope: {"suite_id": _special_suite(spec, scope),
                                              "rule": RULES[scope][0]} for scope in spec.scopes}
        for scope, comparison in report["comparisons"].items():
            key = comparison["suite_id"]
            comparison.update(deltas={}, changed_case_ids=[], note="")
            if report["status"] != "complete":
                comparison["note"] = "任务未完成或仍待复核，保留此前有效基线"
                continue
            metrics = report["metrics"][scope]
            if not metrics["total"]:
                comparison["note"] = "无适用样本"
                continue
            scores = {row["case_id"]: row[scope]["score"] for row in report["results"] if scope in row}
            previous = self._load(key)
            if previous:
                comparison["baseline_timestamp"] = previous["timestamp"]
                comparison["baseline_versions"] = previous.get("versions", {})
                comparison["deltas"] = {
                    field: round(value - previous["metrics"][field], 8)
                    for field, value in metrics.items() if isinstance(value, (int, float))
                    and isinstance(previous["metrics"].get(field), (int, float))
                }
                comparison["changed_case_ids"] = sorted(
                    cid for cid, score in scores.items() if score != previous["scores"].get(cid))
                if previous["timestamp"] >= report["timestamp"]:
                    comparison["note"] = "已有更新的有效基线，保留该基线"
                    continue
            else:
                comparison["note"] = "没有相同来源、题集和评分规则的有效基线，暂不可比较"
            baseline = dict(suite_id=key, timestamp=report["timestamp"], scores=scores,
                            metrics=metrics, versions=report.get("versions", {}))
            if self.path:
                try:
                    atomic_write(suite_path(self.path, key), baseline)
                except OSError:
                    logger.warning("保存专项基线失败 %s", key)
                    comparison["note"] = "保存专项基线失败，仍可查看本次结果"
            else:
                self.memory[key] = baseline
