"""Compare two saved Olist evaluation reports and locate regressions."""

import argparse
import json
from pathlib import Path


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _turn_key(row: dict) -> tuple[str, int, int]:
    return (str(row["group"]), int(row["repetition"]), int(row["turn"]))


def _metric_entries(summary: dict) -> dict[str, float]:
    result = {}
    for name in ("mean_ms", "p95_ms", "mean_tokens", "p95_tokens"):
        value = summary.get(name)
        if isinstance(value, (int, float)):
            result[name] = float(value)
    for name, value in (summary.get("accuracy") or {}).items():
        if value.get("tested"):
            result[f"accuracy.{name}"] = value["passed"] / value["tested"]
    for name, value in (summary.get("metrics") or {}).items():
        if value.get("tested"):
            result[f"metrics.{name}"] = value["passed"] / value["tested"]
    return result


def compare(baseline: dict, candidate: dict) -> dict:
    baseline_summary = baseline.get("summary") or {}
    candidate_summary = candidate.get("summary") or {}
    baseline_metrics = _metric_entries(baseline_summary)
    candidate_metrics = _metric_entries(candidate_summary)
    delta = {
        key: round(candidate_metrics[key] - baseline_metrics[key], 6)
        for key in sorted(set(baseline_metrics) & set(candidate_metrics))
    }

    before = {_turn_key(row): row for row in baseline.get("turns", [])}
    after = {_turn_key(row): row for row in candidate.get("turns", [])}
    regressions = []
    improvements = []
    for key in sorted(set(before) & set(after)):
        old = before[key]
        new = after[key]
        if old["classification"] != new["classification"]:
            item = {
                "group": key[0],
                "repetition": key[1],
                "turn": key[2],
                "question": new.get("question"),
                "source_feedback_id": new.get("source_feedback_id"),
                "before": old["classification"],
                "after": new["classification"],
                "before_failed_checks": [
                    name for name, passed in old.get("checks", {}).items() if passed is False
                ],
                "after_failed_checks": [
                    name for name, passed in new.get("checks", {}).items() if passed is False
                ],
                "errors": new.get("errors", []),
            }
            if old["classification"] == "PASS" and new["classification"] != "PASS":
                regressions.append(item)
            elif old["classification"] != "PASS" and new["classification"] == "PASS":
                improvements.append(item)

    baseline_manifest = baseline.get("manifest") or {}
    candidate_manifest = candidate.get("manifest") or {}
    mismatched_manifest = [
        key
        for key in (
            "git_commit",
            "model",
            "embedding_model",
            "rag_mode",
            "fixture_sha256",
            "sql_case_fingerprint",
            "dataset_snapshot",
        )
        if baseline_manifest.get(key) != candidate_manifest.get(key)
    ]
    return {
        "baseline_run": baseline_manifest.get("run_id"),
        "candidate_run": candidate_manifest.get("run_id"),
        "mismatched_manifest": mismatched_manifest,
        "metric_delta": delta,
        "regressions": regressions,
        "improvements": improvements,
        "added_cases": sorted(set(after) - set(before)),
        "removed_cases": sorted(set(before) - set(after)),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = compare(_load(args.baseline), _load(args.candidate))
    text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
    if args.output:
        args.output.write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
