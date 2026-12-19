"""Retrieval metrics calculated from independently labelled entity IDs."""

from statistics import mean


def retrieval_scores(expected: list[str], actual: list[str], k: int) -> dict:
    if k < 1 or not expected:
        raise ValueError("Nonempty gold labels and positive k required")
    gold = set(expected)
    ranked = list(dict.fromkeys(actual))[:k]
    hits = [rank for rank, item in enumerate(ranked, 1) if item in gold]
    return {
        "recall": len(hits) / len(gold),
        "mrr": 1 / hits[0] if hits else 0.0,
        "precision": len(hits) / k,
    }


def average_scores(records: list[dict], kind: str, k: int) -> dict:
    measured = [
        retrieval_scores(item["gold"][kind], item["actual"][kind], k)
        for item in records
        if item.get("status") == "PASS" and item["gold"].get(kind)
    ]
    return {
        "measured": len(measured),
        **{
            key: mean(row[key] for row in measured) if measured else None
            for key in ("recall", "mrr", "precision")
        },
    }
