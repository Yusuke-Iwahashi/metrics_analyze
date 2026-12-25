from __future__ import annotations

import argparse
import bisect
import json
import math
import os
import sys
from collections import Counter, defaultdict
from pathlib import PurePosixPath
from typing import Any

import understand

from lattix_sarif import load_lattix_sarif, summarize_lattix_sarif


METRIC_WEIGHTS = {
    "Cyclomatic": 0.50,
    "CountLineCodeExe": 0.30,
    "MaxNesting": 0.20,
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read function metrics from an Understand .und project."
    )
    parser.add_argument("--db", required=True, help="Path to an existing Understand database")
    parser.add_argument(
        "--sarif",
        help="Optional Lattix SARIF 2.1.0 report, used only for supplemental information",
    )
    parser.add_argument(
        "--source-root",
        help="Source project root used to create repository-relative paths; defaults to the database parent",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=25,
        help="Number of ranked functions and aggregates to output; 0 means all",
    )
    args = parser.parse_args()
    if args.top < 0:
        parser.error("--top must be 0 or greater")
    return args


def numeric_metric(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def midrank_percentile(sorted_values: list[float], value: float) -> float:
    if not sorted_values:
        raise ValueError("Cannot calculate a percentile from an empty population")
    left = bisect.bisect_left(sorted_values, value)
    right = bisect.bisect_right(sorted_values, value)
    return 100.0 * (left + right) / (2 * len(sorted_values))


def score_functions(functions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    populations = {
        metric: sorted(function["metrics"][metric] for function in functions)
        for metric in METRIC_WEIGHTS
    }
    ranked: list[dict[str, Any]] = []
    for function in functions:
        percentiles = {
            metric: midrank_percentile(populations[metric], function["metrics"][metric])
            for metric in METRIC_WEIGHTS
        }
        breakdown = {
            metric: {
                "percentile": round(percentiles[metric], 4),
                "weight": weight,
                "points": round(percentiles[metric] * weight, 4),
            }
            for metric, weight in METRIC_WEIGHTS.items()
        }
        score = sum(item["points"] for item in breakdown.values())
        ranked.append(
            {
                **function,
                "percentiles": {
                    metric: round(value, 4)
                    for metric, value in percentiles.items()
                },
                "score_breakdown": breakdown,
                "score": score,
            }
        )
    ranked.sort(
        key=lambda function: (
            -function["score"],
            function["path"],
            function["start_line"],
            function["name"],
        )
    )
    for rank, function in enumerate(ranked, start=1):
        function["rank"] = rank
    return ranked


def high_priority_cutoff(ranked: list[dict[str, Any]]) -> float:
    count = max(1, math.ceil(len(ranked) * 0.20))
    return ranked[count - 1]["score"]


def project_relative_path(file_entity: Any, source_root: str) -> str | None:
    absolute_path = os.path.abspath(file_entity.longname())
    try:
        common_path = os.path.commonpath([source_root, absolute_path])
    except ValueError:
        return None
    if os.path.normcase(common_path) != os.path.normcase(source_root):
        return None
    relative_path = os.path.relpath(absolute_path, source_root)
    if relative_path == os.pardir or relative_path.startswith(os.pardir + os.sep):
        return None
    return relative_path.replace("\\", "/")


def function_start_reference(entity: Any) -> tuple[Any, str]:
    begin = entity.ref("Begin")
    if begin is not None:
        return begin, "Begin"
    return entity.ref("Define"), "Define"


def aggregate_paths(
    ranked: list[dict[str, Any]], top: int, cutoff: float
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    by_file: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_directory: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for function in ranked:
        path = PurePosixPath(function["path"])
        by_file[path.as_posix()].append(function)
        for parent in path.parents:
            by_directory[parent.as_posix()].append(function)

    def summarize(groups: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
        summaries = [
            {
                "path": path,
                "highest_score": round(max(item["score"] for item in items), 4),
                "high_priority_function_count": sum(
                    item["score"] >= cutoff for item in items
                ),
            }
            for path, items in groups.items()
        ]
        summaries.sort(key=lambda item: (-item["highest_score"], item["path"]))
        return summaries if top == 0 else summaries[:top]

    return summarize(by_file), summarize(by_directory)


def collect_functions(
    db: Any, source_root: str
) -> tuple[list[dict[str, Any]], Counter[str], int]:
    scored: list[dict[str, Any]] = []
    excluded: Counter[str] = Counter()
    function_entities = db.ents("Function")

    for entity in function_entities:
        metrics = {
            metric: entity.metric(metric, "raw")
            for metric in METRIC_WEIGHTS
        }
        if not all(numeric_metric(value) for value in metrics.values()):
            excluded["missing_or_non_numeric_metrics"] += 1
            continue

        begin, start_reference = function_start_reference(entity)
        end = entity.ref("End")
        if begin is None or end is None:
            excluded["missing_start_or_end_reference"] += 1
            continue

        begin_file = begin.file()
        end_file = end.file()
        if (
            begin_file is None
            or end_file is None
            or begin_file.id() != end_file.id()
            or begin.line() < 1
            or end.line() < begin.line()
        ):
            excluded["invalid_source_range"] += 1
            continue

        path = project_relative_path(begin_file, source_root)
        if not path:
            excluded["file_outside_source_root_or_missing_path"] += 1
            continue

        scored.append(
            {
                "name": entity.longname() or entity.name(),
                "kind": entity.kindname(),
                "path": path.replace("\\", "/"),
                "start_line": begin.line(),
                "end_line": end.line(),
                "start_reference": start_reference,
                "metrics": {
                    metric: value
                    for metric, value in metrics.items()
                },
            }
        )

    return scored, excluded, len(function_entities)


def build_report(
    db_path: str, top: int, source_root: str | None = None, sarif_path: str | None = None
) -> dict[str, Any]:
    if not os.path.exists(db_path):
        raise FileNotFoundError(f"E_DB_NOT_FOUND: Understand database not found: {db_path}")
    resolved_source_root = os.path.abspath(source_root or os.path.dirname(db_path))
    if not os.path.isdir(resolved_source_root):
        raise FileNotFoundError(
            f"E_SOURCE_ROOT_NOT_FOUND: Source root is not a directory: {resolved_source_root}"
        )

    try:
        db = understand.open(db_path)
    except understand.UnderstandError as error:
        raise RuntimeError(f"E_UNDERSTAND_OPEN: {error}") from error

    try:
        functions, excluded, total_functions = collect_functions(db, resolved_source_root)
        if not functions:
            raise RuntimeError(
                "E_NO_SCORABLE_FUNCTIONS: No functions have all required metrics "
                "and a valid source range."
            )

        ranked = score_functions(functions)
        cutoff = high_priority_cutoff(ranked)
        for function in ranked:
            function["high_priority"] = function["score"] >= cutoff

        files, directories = aggregate_paths(ranked, top, cutoff)
        output_functions = ranked if top == 0 else ranked[:top]
        output_functions = [
            {**function, "score": round(function["score"], 4)}
            for function in output_functions
        ]
        languages = db.language()
        report = {
            "schema_version": "understand-review-priority/v1",
            "project_name": os.path.basename(os.path.normpath(db_path)).removesuffix(".und"),
            "languages": list(languages) if languages else [],
            "total_files": len(db.files()),
            "total_function_entities": total_functions,
            "scored_function_count": len(ranked),
            "excluded_function_count": sum(excluded.values()),
            "excluded_reasons": dict(sorted(excluded.items())),
            "metric_weights": METRIC_WEIGHTS,
            "normalization": "midrank_percentile_within_scored_functions",
            "high_priority_definition": {
                "share": 0.20,
                "minimum_count": 1,
                "ties_at_boundary_included": True,
                "cutoff_score": round(cutoff, 4),
                "count_is_reference_only": len(ranked) < 5,
            },
            "ranked_functions": output_functions,
            "files": files,
            "directories": directories,
        }
        if sarif_path is not None:
            document, repairs = load_lattix_sarif(sarif_path)
            report["sarif"] = summarize_lattix_sarif(
                db, document, repairs, resolved_source_root, top, ranked_functions=ranked
            )
        return report
    finally:
        db.close()


def main() -> int:
    args = parse_args()
    try:
        report = build_report(args.db, args.top, args.source_root, args.sarif)
    except FileNotFoundError as error:
        print(str(error), file=sys.stderr)
        return 2
    except understand.UnderstandError as error:
        print(f"E_UNDERSTAND_READ: {error}", file=sys.stderr)
        return 2
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 2
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2
    except OSError as error:
        print(f"E_IO: {error}", file=sys.stderr)
        return 2

    json.dump(report, sys.stdout, ensure_ascii=False, separators=(",", ":"))
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
