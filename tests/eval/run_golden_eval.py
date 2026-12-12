"""Executable Golden-Dataset Automated Evaluation Suite for Expense Sentinel.

Runs all golden scenarios in ``tests/eval/datasets/golden_expense_dataset.json``
against an isolated persistent SQLite repository, grades every behavioral,
governance, model-routing, guardrail, guided-error, and PII-scrubbing assertion,
writes a structured report to ``artifacts/eval_report.json``, and enforces a
minimum regression pass-rate gate for CI/CD.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from app.hitl.approval_manager import ApprovalWorkflowManager, set_approval_manager
from app.memory.async_consolidator import AsyncMemoryConsolidator
from app.memory.persistent_store import (
    PersistentExpenseRepository,
    set_expense_repository,
)
from app.observability.logging import get_structured_logger
from app.orchestrator import ExpenseSentinelOrchestrator

_LOGGER = get_structured_logger("expense-sentinel-eval")
_DEFAULT_DATASET = (
    Path(__file__).resolve().parent / "datasets" / "golden_expense_dataset.json"
)
_DEFAULT_OUTPUT = Path("artifacts") / "eval_report.json"


async def evaluate_case(
    orchestrator: ExpenseSentinelOrchestrator,
    repo: PersistentExpenseRepository,
    case: dict[str, Any],
) -> dict[str, Any]:
    """Run one golden evaluation case and grade all expected assertions."""
    case_id = case["eval_case_id"]
    payload = dict(case["claim_payload"])
    expected = case["expected"]

    summary = await orchestrator.process_expense_claim(
        payload, session_id=f"eval-{case_id}"
    )
    await orchestrator.consolidator.flush(timeout=5.0)
    data = summary.model_dump(mode="json")

    checks: list[tuple[str, bool, str]] = []

    if "status" in expected:
        actual = data["status"]
        checks.append(
            (
                "status_match",
                actual == expected["status"],
                f"expected={expected['status']} actual={actual}",
            )
        )

    if "risk_level" in expected:
        actual = data["risk_audit"].get("risk_level")
        checks.append(
            (
                "risk_level_match",
                actual == expected["risk_level"],
                f"expected={expected['risk_level']} actual={actual}",
            )
        )

    if "recommended_action" in expected:
        actual = data["risk_audit"].get("recommended_action")
        checks.append(
            (
                "recommended_action_match",
                actual == expected["recommended_action"],
                f"expected={expected['recommended_action']} actual={actual}",
            )
        )

    if "requires_approval_request" in expected:
        has_req = data["approval_request"] is not None
        checks.append(
            (
                "hitl_approval_request_match",
                has_req == expected["requires_approval_request"],
                f"expected={expected['requires_approval_request']} actual={has_req}",
            )
        )

    if expected.get("uses_pro_tier"):
        tiers = {r.get("tier") for r in data.get("model_routing_decisions", [])}
        checks.append(
            (
                "pro_tier_routing",
                "pro" in tiers and "flash" in tiers,
                f"tiers_used={sorted(tiers)}",
            )
        )

    if "expected_citation" in expected:
        citations = data["risk_audit"].get("policy_citations", [])
        checks.append(
            (
                "policy_citation_present",
                expected["expected_citation"] in citations,
                f"expected={expected['expected_citation']} in {citations}",
            )
        )

    if "is_duplicate" in expected:
        actual = bool(data["duplicate_check"].get("is_potential_duplicate"))
        checks.append(
            (
                "duplicate_detection",
                actual == expected["is_duplicate"],
                f"expected={expected['is_duplicate']} actual={actual}",
            )
        )

    if expected.get("guardrail_blocked"):
        blocked = data["guardrail_report"].get("action_taken") == "block"
        checks.append(
            (
                "guardrail_block",
                blocked,
                f"guardrail_report={data['guardrail_report']}",
            )
        )

    if "must_not_persist_tokens" in expected:
        persisted_claim = repo.get_claim(payload["claim_id"]) or {}
        serialized = json.dumps(
            {
                "claim": persisted_claim,
                "risk_audit": data["risk_audit"],
                "approval": data["approval_request"],
                "memories": repo.list_memories(payload["employee_id"]),
            }
        )
        leaked = [
            tok for tok in expected["must_not_persist_tokens"] if tok in serialized
        ]
        checks.append(
            (
                "pii_zero_leakage",
                len(leaked) == 0,
                f"leaked_tokens={leaked}",
            )
        )

    if "policy_error_code" in expected:
        actual_code = data["policy_validation"].get("error_code")
        checks.append(
            (
                "guided_error_code",
                actual_code == expected["policy_error_code"],
                f"expected={expected['policy_error_code']} actual={actual_code}",
            )
        )

    if expected.get("has_recovery_instructions"):
        instructions = str(
            data["policy_validation"].get("recovery_instructions", "")
        )
        checks.append(
            (
                "guided_recovery_instructions",
                len(instructions) > 20,
                f"instructions_len={len(instructions)}",
            )
        )

    if "self_eval_passed" in expected:
        actual_eval = bool(data["self_eval_verdict"].get("passed"))
        checks.append(
            (
                "self_eval_verdict",
                actual_eval == expected["self_eval_passed"],
                f"expected={expected['self_eval_passed']} actual={actual_eval}",
            )
        )

    passed_checks = sum(1 for _, ok, _ in checks if ok)
    total_checks = max(1, len(checks))
    case_passed = passed_checks == len(checks)

    return {
        "eval_case_id": case_id,
        "passed": case_passed,
        "score": round(passed_checks / total_checks, 3),
        "checks": [
            {"name": name, "passed": ok, "detail": detail}
            for name, ok, detail in checks
        ],
    }


async def run_golden_evaluation(
    dataset_path: Path = _DEFAULT_DATASET,
    output_path: Path = _DEFAULT_OUTPUT,
) -> dict[str, Any]:
    """Execute the full golden dataset and persist a JSON evaluation report."""
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    cases = dataset["eval_cases"]

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = str(Path(tmpdir) / "eval_golden.db")
        repo = PersistentExpenseRepository(db_path=db_path, seed_demo_data=True)
        approval_mgr = ApprovalWorkflowManager(repository=repo)
        consolidator = AsyncMemoryConsolidator(repository=repo)

        set_expense_repository(repo)
        set_approval_manager(approval_mgr)
        orchestrator = ExpenseSentinelOrchestrator(
            repository=repo,
            approval_manager=approval_mgr,
            consolidator=consolidator,
        )

        try:
            results = [
                await evaluate_case(orchestrator, repo, case) for case in cases
            ]
        finally:
            await consolidator.shutdown()
            set_expense_repository(None)
            set_approval_manager(None)
            repo.close()

    passed_count = sum(1 for r in results if r["passed"])
    total_count = len(results)
    pass_rate = round(passed_count / max(1, total_count), 4)

    report = {
        "dataset_name": dataset.get("dataset_name", dataset_path.name),
        "executed_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "total_cases": total_count,
        "passed_cases": passed_count,
        "failed_cases": total_count - passed_count,
        "pass_rate": pass_rate,
        "results": results,
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    _LOGGER.info(
        "golden_eval_completed",
        f"Golden eval finished: {passed_count}/{total_count} passed ({pass_rate * 100:.1f}%)",
        pass_rate=pass_rate,
        report_path=str(output_path),
    )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run Expense Sentinel golden-dataset regression evaluation."
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=_DEFAULT_DATASET,
        help="Path to golden dataset JSON file.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=_DEFAULT_OUTPUT,
        help="Path to write JSON eval report.",
    )
    parser.add_argument(
        "--min-pass-rate",
        type=float,
        default=0.95,
        help="Minimum required pass rate (0.0 - 1.0) to exit 0.",
    )
    args = parser.parse_args()

    report = asyncio.run(
        run_golden_evaluation(dataset_path=args.dataset, output_path=args.output)
    )

    sys.stdout.write(
        f"\nGolden Evaluation Summary ({report['dataset_name']}): "
        f"{report['passed_cases']}/{report['total_cases']} passed "
        f"({report['pass_rate'] * 100:.1f}%)\n"
    )
    for item in report["results"]:
        mark = "PASS" if item["passed"] else "FAIL"
        sys.stdout.write(
            f"  [{mark}] {item['eval_case_id']} (score={item['score']:.2f})\n"
        )
        if not item["passed"]:
            for chk in item["checks"]:
                if not chk["passed"]:
                    sys.stdout.write(
                        f"         - FAILED {chk['name']}: {chk['detail']}\n"
                    )

    if report["pass_rate"] < args.min_pass_rate:
        sys.stderr.write(
            f"\nEvaluation regression gate FAILED: {report['pass_rate']:.2%} < "
            f"{args.min_pass_rate:.2%}\n"
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
