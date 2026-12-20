"""AI collaboration model (Phase 1, mock-only).

- Claude = Research Agent: searches/collects external data (market, topic,
  trend, user need, product, affiliate). Phase 1: MockClaudeResearchAdapter
  returning structured ResearchResult findings with sources. No real Claude.
- Mu = Orchestrator / Data Operator: receives the goal, decomposes it into
  ResearchTasks for Claude, validates/evaluates returned results, requests
  bounded supplemental research when evidence is insufficient, normalizes
  accepted findings and distributes them to the correct Series/Episode/Product.
  Mu is the engine-side coordinator, NOT a second research agent.
- User = final approver. No AI module may create DECISION records or write
  approval fields; the engine enforces this by field-level permissions.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from urllib.parse import urlparse

from .models import APPROVAL_FIELDS, DataLayer, new_id


class PermissionDenied(Exception):
    pass


@dataclass(frozen=True)
class ModuleSpec:
    name: str
    version: str
    layer: DataLayer
    dependencies: tuple = ()
    allowed_snapshot_fields: frozenset = frozenset()
    max_retries: int = 2
    agent: str = "mu_orchestrator"  # mu_orchestrator | mock_claude_research

    def check_output(self, layer: DataLayer, snapshot_fields: dict):
        if layer == DataLayer.DECISION:
            raise PermissionDenied(f"module {self.name} may not create DECISION records")
        if layer != self.layer:
            raise PermissionDenied(
                f"module {self.name} may write {self.layer.value}, not {layer.value}")
        bad = set(snapshot_fields) & APPROVAL_FIELDS
        if bad:
            raise PermissionDenied(
                f"module {self.name} may not write approval fields {sorted(bad)}")
        extra = set(snapshot_fields) - set(self.allowed_snapshot_fields)
        if extra:
            raise PermissionDenied(
                f"module {self.name} may not write snapshot fields {sorted(extra)}")


COMMON_FIELDS = frozenset({
    "title", "summary", "research_status", "workflow_status", "score",
    "recommendation", "evidence_count", "series_id", "product_ids", "error",
    "data_quality",  # "sufficient" | "insufficient_data" (not a quality score)
    # Episode editorial group (stored/evaluated separately from commercial)
    "editorial_summary", "editorial_angle", "cultural_notes",
    "editorial_score", "editorial_evidence_log_ids",
    # Episode commercial group
    "commercial_summary", "integration_position", "integration_method",
    "affiliate_opportunity", "commercial_score", "commercial_evidence_log_ids",
})

MODULES = {
    "claude_research": ModuleSpec(
        "claude_research", "1.0.0", DataLayer.RAW_SOURCE, (),
        COMMON_FIELDS, agent="mock_claude_research"),
    "mu_normalize": ModuleSpec(
        "mu_normalize", "1.0.0", DataLayer.NORMALIZED, ("claude_research",),
        COMMON_FIELDS, agent="mu_orchestrator"),
    "mu_evaluate": ModuleSpec(
        "mu_evaluate", "1.0.0", DataLayer.ANALYSIS, ("mu_normalize",),
        COMMON_FIELDS, agent="mu_orchestrator"),
}

WORKFLOW_STEPS = ["claude_research", "mu_normalize", "mu_evaluate"]

REQUIRED_FIELDS = {
    "series": ["market_demand", "trend", "user_need", "competition"],
    "episode": ["cultural_context", "storytelling_angle", "audience_interest",
                "integration_opportunity"],
    "product": ["market_demand", "competition", "affiliate_potential", "user_need"],
}

MAX_SUPPLEMENTAL_ROUNDS = 2


@dataclass
class ResearchTask:
    """Created by MuOrchestrator and assigned to the Claude research adapter.

    evidence_criteria: what counts as acceptable evidence for this task.
    completion_conditions: conditions Mu checks before accepting the result
    as complete (otherwise a bounded supplemental task is issued).
    """
    workflow: str
    entity_type: str
    entity_id: str
    objective: str
    questions: list
    required_fields: list
    evidence_criteria: list = field(default_factory=list)
    completion_conditions: list = field(default_factory=list)
    max_rounds: int = MAX_SUPPLEMENTAL_ROUNDS + 1
    round: int = 1
    missing_data: list = field(default_factory=list)
    keyword: str = ""
    keyword_origin: str = "MANUAL"
    evidence_references: list = field(default_factory=list)
    task_id: str = field(default_factory=lambda: new_id("task"))

    def to_dict(self):
        return asdict(self)


@dataclass
class ResearchResult:
    """Structured result returned by the Claude research adapter."""
    task_id: str
    findings: dict
    sources: list
    evidence: list
    gaps: list
    confidence: float

    def to_dict(self):
        return asdict(self)


class MockClaudeResearchAdapter:
    """Mock Claude Research Agent. Modes exist for fault/insufficiency tests:
    normal | insufficient_then_ok | always_insufficient |
    missing_sources_then_ok | missing_sources_always | irrelevant
    """

    def __init__(self, mode: str = "normal"):
        self.mode = mode
        self.executed_tasks: list[ResearchTask] = []

    def execute(self, task: ResearchTask, title: str) -> ResearchResult:
        self.executed_tasks.append(task)
        findings = {f: f"[MOCK Claude] {f} cho '{title}'" for f in task.required_fields}
        sources = [
            {"title": f"[MOCK] Nguồn thị trường về {title}",
             "url": "mock://source/market", "snippet": "Dữ liệu giả lập."},
            {"title": f"[MOCK] Nguồn xu hướng về {title}",
             "url": "mock://source/trends", "snippet": "Dữ liệu giả lập."},
            {"title": f"[MOCK] Nguồn người dùng về {title}",
             "url": "mock://source/users", "snippet": "Dữ liệu giả lập."},
        ]
        gaps, confidence = [], 0.82
        first_round = task.round == 1
        if self.mode == "always_insufficient" or (self.mode == "insufficient_then_ok" and first_round):
            for f in task.required_fields[2:]:
                findings.pop(f, None)
            gaps = list(task.required_fields[2:])
            confidence = 0.45
        if self.mode == "missing_sources_always" or (self.mode == "missing_sources_then_ok" and first_round):
            sources = []
            gaps = ["sources"]
            confidence = 0.4
        if self.mode == "irrelevant":
            findings = {f: "[MOCK] nội dung không liên quan" for f in task.required_fields}
            confidence = 0.3
        return ResearchResult(
            task_id=task.task_id, findings=findings, sources=sources,
            evidence=[s["url"] for s in sources], gaps=gaps, confidence=confidence)


class MuOrchestrator:
    """Engine-side coordinator / validator / normalizer / distributor."""

    def create_task(self, workflow, entity_type, entity_id, title,
                    keyword="", keyword_origin="MANUAL",
                    evidence_references=None) -> ResearchTask:
        required = REQUIRED_FIELDS[entity_type]
        return ResearchTask(
            workflow=workflow, entity_type=entity_type, entity_id=entity_id,
            objective=f"Nghiên cứu {entity_type} '{title}'",
            questions=[f"Thu thập bằng chứng về {f} cho '{title}'" for f in required],
            required_fields=list(required),
            evidence_criteria=[
                "Mỗi required_field có finding không rỗng, liên quan trực tiếp tới chủ đề",
                "Nguồn độc lập theo loại nhiệm vụ: thường >=2 nguồn độc lập; "
                "một nguồn primary/official duy nhất có thể được chấp nhận kèm "
                "limitation ghi rõ; nguồn sao chép (cùng domain/nội dung) "
                "không tính là độc lập",
                "Evidence truy vết được tới nguồn; không dùng kết luận không có nguồn",
                "Confidence >= 0.5; gaps phải được khai báo tường minh",
            ],
            completion_conditions=[
                "Đủ mọi required_fields: " + ", ".join(required),
                "Đạt evidence_criteria (nguồn, liên quan, confidence)",
                "Không còn missing_data chưa được bổ sung trong giới hạn vòng",
            ],
            keyword=keyword, keyword_origin=keyword_origin,
            evidence_references=list(evidence_references or []),
        )

    def supplemental_task(self, task: ResearchTask, missing: list) -> ResearchTask:
        return ResearchTask(
            workflow=task.workflow, entity_type=task.entity_type,
            entity_id=task.entity_id,
            objective=f"Bổ sung dữ liệu còn thiếu cho '{task.objective}'",
            questions=[f"Bổ sung: {m}" for m in missing],
            required_fields=list(task.required_fields),
            evidence_criteria=list(task.evidence_criteria),
            completion_conditions=list(task.completion_conditions) + [
                "Bổ sung đủ missing_data: " + ", ".join(missing)],
            max_rounds=task.max_rounds, round=task.round + 1,
            missing_data=list(missing), keyword=task.keyword,
            keyword_origin=task.keyword_origin,
            evidence_references=list(task.evidence_references),
        )

    @staticmethod
    def rank_episodes(episodes: list) -> list:
        """Rank Episodes by editorial value ONLY.

        commercial_score is deliberately never read here, so affiliate /
        commercial potential cannot raise an Episode's editorial ranking.
        Episodes without an editorial score (e.g. insufficient_data) sort last.
        """
        return sorted(
            episodes,
            key=lambda e: (e.get("editorial_score") is not None,
                           e.get("editorial_score") or 0),
            reverse=True)

    @staticmethod
    def _source_domain(source: dict) -> str:
        url = str(source.get("url", "")).strip()
        parsed = urlparse(url)
        domain = (parsed.netloc or "").lower()
        if parsed.scheme == "mock" and parsed.path:
            domain = f"{domain}/{parsed.path.strip('/').split('/')[0]}"
        return domain

    @staticmethod
    def _source_content_key(source: dict) -> str:
        return " ".join(
            " ".join(str(source.get(k, "")).lower().split())
            for k in ("title", "snippet")).strip()

    @staticmethod
    def _is_primary_source(source: dict) -> bool:
        kind = str(source.get("source_type") or source.get("type") or "").lower()
        reliability = str(source.get("reliability") or "").lower()
        return kind in ("primary", "official") or reliability in ("primary", "official")

    def assess_sources(self, task: ResearchTask, result: ResearchResult) -> dict:
        """Evidence rule by task type, not a rigid 2-source rule for all:
        normally >=2 independent sources; ONE primary/official source may be
        accepted with an explicit limitation recorded. Copied sources (same
        domain OR same normalized content) count once. No sources is always
        insufficient."""
        sources = [s for s in result.sources
                   if isinstance(s, dict) and str(s.get("url", "")).strip()]
        # Union-find: sources sharing a domain or copied content are one
        # independence group, however many URLs they span.
        parent = list(range(len(sources)))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        for i in range(len(sources)):
            for j in range(i + 1, len(sources)):
                same_domain = (self._source_domain(sources[i])
                               == self._source_domain(sources[j]))
                ci, cj = (self._source_content_key(sources[i]),
                          self._source_content_key(sources[j]))
                if same_domain or (ci and ci == cj):
                    parent[find(i)] = find(j)
        groups = {}
        for i, source in enumerate(sources):
            groups.setdefault(find(i), source)
        independent = list(groups.values())
        limitations = []
        if len(independent) >= 2:
            sufficient = True
        elif len(independent) == 1 and self._is_primary_source(independent[0]):
            sufficient = True
            limitations.append(
                "single_primary_source: accepted on one primary/official "
                f"source ({independent[0].get('url')}); corroboration pending")
        else:
            sufficient = False
        return {"sufficient": sufficient,
                "independent_source_count": len(independent),
                "raw_source_count": len(sources),
                "limitations": limitations}

    def validate(self, task: ResearchTask, result: ResearchResult, title: str) -> dict:
        """Validate schema, source presence/independence/reliability,
        relevance, completeness, dedupe."""
        problems = []
        if result.task_id != task.task_id:
            problems.append("task_id_mismatch")
        missing = [f for f in task.required_fields
                   if not str(result.findings.get(f, "")).strip()]
        if missing:
            problems.append(f"missing_fields:{','.join(missing)}")
        assessment = self.assess_sources(task, result)
        if not assessment["sufficient"]:
            problems.append("insufficient_sources")
            missing = missing + ["sources"]
        relevant = any(title.lower() in str(v).lower() for v in result.findings.values())
        if not relevant:
            problems.append("irrelevant_findings")
            missing = missing + ["relevant_findings"]
        if result.confidence < 0.5:
            problems.append("low_confidence")
        return {"accepted": not problems, "problems": problems,
                "missing_data": sorted(set(missing)),
                "confidence": result.confidence,
                "source_assessment": assessment,
                "limitations": assessment["limitations"]}

    def normalize(self, entity_type: str, title: str, result: ResearchResult) -> dict:
        return {
            "normalized": {
                "topic": title, "entity_type": entity_type,
                "findings": dict(result.findings),
                "source_urls": [s["url"] for s in result.sources],
                "confidence": result.confidence,
            }
        }

    def evaluate(self, entity_type: str, title: str, result: ResearchResult | None,
                 product_count: int = 0, evidence_log_ids: list | None = None) -> dict:
        """Mu scores/evaluates and prepares distribution to the entity snapshot.

        For Episodes, editorial and commercial groups are scored independently:
        commercial potential can never inflate editorial value.
        """
        evidence_log_ids = evidence_log_ids or []
        base = 55 + (len(title) % 30)
        if entity_type == "episode":
            editorial_score = min(95, base + 10)
            commercial_score = min(95, 40 + product_count * 15 + (len(title) % 20))
            editorial = {
                "editorial_summary": f"[MOCK] Giá trị văn hóa/kể chuyện của '{title}'",
                "editorial_angle": "Góc kể chuyện văn hóa, thông tin hữu ích",
                "cultural_notes": "[MOCK] Bối cảnh văn hóa cần kiểm chứng bằng nguồn thật ở phase sau",
                "editorial_score": editorial_score,
                "editorial_evidence_log_ids": list(evidence_log_ids),
            }
            commercial = {
                "commercial_summary": f"[MOCK] Tiềm năng tích hợp sản phẩm vào '{title}'",
                "integration_position": "Giữa nội dung, sau phần giá trị chính",
                "integration_method": "Giới thiệu tự nhiên gắn với câu chuyện",
                "affiliate_opportunity": "[MOCK] Có cơ hội affiliate, cần dữ liệu thật để xác nhận",
                "commercial_score": commercial_score,
                "commercial_evidence_log_ids": list(evidence_log_ids),
            }
            snapshot = {
                "research_status": "analyzed", "workflow_status": "waiting_approval",
                "data_quality": "sufficient",
                "score": editorial_score,  # headline score = editorial, not commercial
                "summary": editorial["editorial_summary"],
                "recommendation": "proceed_to_review", **editorial, **commercial,
            }
            return {"payload": {"agent": "mu_orchestrator",
                                "editorial": editorial, "commercial": commercial},
                    "snapshot": snapshot}
        score = min(95, base + 5)
        snapshot = {
            "research_status": "analyzed", "workflow_status": "waiting_approval",
            "data_quality": "sufficient", "score": score,
            "summary": f"[MOCK Mu] Đánh giá tổng hợp cho {title} từ kết quả Claude",
            "recommendation": "proceed_to_review",
        }
        return {"payload": {"agent": "mu_orchestrator", "score": score,
                            "evaluation": snapshot["summary"]},
                "snapshot": snapshot}
