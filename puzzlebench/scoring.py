"""Development shortcuts must never supply an official prefix score."""

from .sandbox import BenchmarkError


DEFAULT_BACKTRACK = 20


def development_best(record):
    return max(record.get("development_best_score", 0), record.get("best_score", 0))


def development_window(record, levels):
    """Return the actual boards to run and the last (possibly odd) skipped board."""
    c = record["conditions"]
    if not levels or levels[0][0] != 1:
        raise BenchmarkError("Expected a complete evaluation range starting at level 1")
    if not c.get("evaluation_resume_from_best", False) or not record["rounds"]:
        return levels, 0
    last = record["rounds"][-1]
    if last.get("verification") and not last["verification"]["complete"] and last["evaluation"]["complete"]:
        return levels, 0  # A suffix cleared the end but its solver broke in the prefix.
    target = max(1, development_best(record) - c["evaluation_backtrack_levels"])
    for index, (number, _) in enumerate(levels):
        if number >= target:
            return levels[index:], levels[index - 1][0] if index else 0
    raise BenchmarkError("Development best is outside the saved corpus")


def promote_verified(record, row, score):
    if "best_workspace" not in record or score > record["best_score"]:
        record.update(best_score=score, best_workspace=row["workspace"],
                      best_workspace_sha256=row["workspace_sha256"])


def pending_candidate(record):
    number = record.get("development_best_round")
    if number is not None:
        row = record["rounds"][number - 1]
        if (row["score_kind"] == "provisional" and row["score"] > record["best_score"]
                and "verification" not in row):
            return row
    return None


def record_round(record, row, start, assumed_through):
    summary = row["evaluation"]
    score = summary["highest_passed"]
    failure = summary["first_failure"] or {}
    if (not score and assumed_through and failure.get("level") == start
            and failure.get("status") in {"invalid_solution", "solver_error", "timeout", "output_limit"}):
        score = assumed_through
    best = development_best(record)
    replace_tie = score == best and score > record["best_score"] and pending_candidate(record) is None
    row.update(score=score, score_kind="provisional" if assumed_through else "verified",
               evaluation_start=start, assumed_through=assumed_through,
               complete=not assumed_through and summary["complete"])
    record["rounds"].append(row)
    record["last_score"] = score
    record["stale_count"] = 0 if score > best else record["stale_count"] + 1
    if score > best or replace_tie or ("development_best_round" not in record and score == best):
        record.update(development_best_score=score, development_best_round=row["round"])
    if not assumed_through:
        promote_verified(record, row, score)
