from __future__ import annotations

import json
import os
import re
from collections import Counter
from typing import Any
from urllib.parse import unquote, urlsplit


def repair_lattix_underscore_escapes(text: str) -> tuple[str, int]:
    result: list[str] = []
    in_string = False
    count = 0
    index = 0
    while index < len(text):
        char = text[index]
        if in_string and char == "\\" and index + 1 < len(text):
            following = text[index + 1]
            if following == "_":
                result.append("\\\\_")
                count += 1
            else:
                result.append(char + following)
            index += 2
            continue
        if char == '"':
            in_string = not in_string
        result.append(char)
        index += 1
    return "".join(result), count


def load_lattix_sarif(path: str) -> tuple[dict[str, Any], int]:
    with open(path, encoding="utf-8-sig") as file:
        original = file.read()
    repaired, repairs = repair_lattix_underscore_escapes(original)
    try:
        document = json.loads(repaired)
    except json.JSONDecodeError as error:
        raise ValueError(f"E_SARIF_INVALID: {error}") from error
    if not isinstance(document, dict) or document.get("version") != "2.1.0":
        raise ValueError("E_SARIF_INVALID: expected a SARIF 2.1.0 object")
    runs = document.get("runs")
    if not isinstance(runs, list) or not runs:
        raise ValueError("E_SARIF_INVALID: runs must be a non-empty array")
    for run in runs:
        if not isinstance(run, dict):
            raise ValueError("E_SARIF_INVALID: run must be an object")
        tool = run.get("tool")
        driver = tool.get("driver") if isinstance(tool, dict) else None
        if not isinstance(driver, dict) or driver.get("name") != "Lattix":
            raise ValueError("E_SARIF_INVALID: only Lattix SARIF is supported")
        if not isinstance(run.get("results"), list):
            raise ValueError("E_SARIF_INVALID: results must be an array")
        if not all(isinstance(item, dict) for item in run["results"]):
            raise ValueError("E_SARIF_INVALID: every result must be an object")
    return document, repairs


def location_path(location: Any, source_root: str) -> str | None:
    if not isinstance(location, dict):
        return None
    physical = location.get("physicalLocation")
    if not isinstance(physical, dict):
        return None
    artifact = physical.get("artifactLocation")
    if not isinstance(artifact, dict) or artifact.get("uriBaseId"):
        return None
    uri = artifact.get("uri")
    if not isinstance(uri, str) or not uri:
        return None
    parsed = urlsplit(uri)
    if parsed.query or parsed.fragment:
        return None
    if parsed.scheme.lower() == "file":
        if parsed.netloc not in ("", "localhost"):
            return None
        path = unquote(parsed.path)
        if os.name == "nt" and re.match(r"^/[A-Za-z]:/", path):
            path = path[1:]
    elif not parsed.scheme or (len(parsed.scheme) == 1 and uri[1:3] in (":/", ":\\")):
        path = unquote(uri)
    else:
        return None
    absolute = os.path.abspath(path if os.path.isabs(path) else os.path.join(source_root, path))
    try:
        common = os.path.commonpath([source_root, absolute])
    except ValueError:
        return None
    if os.path.normcase(common) != os.path.normcase(source_root):
        return None
    return os.path.relpath(absolute, source_root).replace("\\", "/")


def candidate_callers(
    db: Any, target: str, relative_file: str, source_root: str
) -> list[dict[str, Any]]:
    target_file = os.path.normcase(os.path.join(source_root, relative_file.replace("/", os.sep)))
    matches: dict[tuple[str, int], dict[str, Any]] = {}
    for entity in db.lookup(re.compile("^" + re.escape(target) + "$"), "Function"):
        if entity.name() != target:
            continue
        for ref in entity.refs("Callby"):
            file = ref.file()
            caller = ref.ent()
            if file is None or caller is None or ref.line() < 1:
                continue
            if os.path.normcase(os.path.abspath(file.longname())) != target_file:
                continue
            name = caller.longname() or caller.name()
            matches[(name, ref.line())] = {"function": name, "line": ref.line()}
    return sorted(matches.values(), key=lambda item: (item["line"], item["function"]))


def summarize_lattix_sarif(
    db: Any, document: dict[str, Any], repairs: int, source_root: str, top: int,
    ranked_functions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    files: dict[str, Counter[str]] = {}
    candidates_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}
    examples: list[dict[str, Any]] = []
    impact_counts: Counter[int] = Counter()
    impact_files: dict[int, set[str]] = {}
    impact_unresolved: Counter[int] = Counter()
    impact_sources: dict[tuple[int, str], set[str]] = {}
    impact_edge_unresolved: Counter[int] = Counter()
    results_without_impact_level = 0
    total = 0
    no_local_location = 0
    unsupported_candidate_finding_count = 0
    candidate_finding_count = 0
    for run_index, run in enumerate(document["runs"]):
        automation = run.get("automationDetails")
        report_id = automation.get("id") if isinstance(automation, dict) else None
        impact_match = re.fullmatch(
            r"影響\(UsedBy\)レポート\s+([1-9][0-9]*)\s+レベル(?:\s+\([^)]*\))?",
            report_id,
        ) if isinstance(report_id, str) else None
        impact_level = int(impact_match.group(1)) if impact_match else None
        for result_index, result in enumerate(run["results"]):
            total += 1
            locations = result.get("locations", [])
            if not isinstance(locations, list):
                raise ValueError("E_SARIF_INVALID: locations must be an array")
            normalized = [location_path(location, source_root) for location in locations]
            if impact_level is None:
                results_without_impact_level += 1
            else:
                impact_counts[impact_level] += 1
                impacted = impact_files.setdefault(impact_level, set())
                resolved_impact = False
                sources: set[str] = set()
                targets: set[str] = set()
                unresolved_role = False
                for location, path in zip(locations, normalized):
                    physical = location.get("physicalLocation") if isinstance(location, dict) else None
                    artifact = physical.get("artifactLocation") if isinstance(physical, dict) else None
                    description = artifact.get("description") if isinstance(artifact, dict) else None
                    if isinstance(description, dict) and description.get("text") == "Used By" and path is not None:
                        impacted.add(path)
                        targets.add(path)
                        resolved_impact = True
                    if isinstance(description, dict) and description.get("text") in ("サブシステム", "Used By"):
                        if path is None:
                            unresolved_role = True
                        elif description.get("text") == "サブシステム":
                            sources.add(path)
                if not resolved_impact:
                    impact_unresolved[impact_level] += 1
                if len(sources) == 1 and len(targets) == 1 and not unresolved_role:
                    target = next(iter(targets))
                    impact_sources.setdefault((impact_level, target), set()).update(sources)
                else:
                    impact_edge_unresolved[impact_level] += 1
            paths = sorted({path for path in normalized if path is not None})
            if not paths:
                no_local_location += 1
            level = result.get("level")
            if not isinstance(level, str):
                level = "unknown"
            for path in paths:
                files.setdefault(path, Counter())[level] += 1

            message = result.get("message")
            text = message.get("text") if isinstance(message, dict) else None
            if text is not None and not isinstance(text, str):
                raise ValueError("E_SARIF_INVALID: message.text must be a string")
            match = re.fullmatch(r"Invoke\s*:\s*([A-Za-z_][A-Za-z0-9_]*)", text or "")
            callers: list[dict[str, Any]] = []
            candidate_status = "unsupported_or_ambiguous_location"
            if len(locations) == 1 and len(paths) == 1 and match:
                key = (os.path.normcase(paths[0]), match.group(1))
                if key not in candidates_cache:
                    candidates_cache[key] = candidate_callers(db, match.group(1), paths[0], source_root)
                callers = candidates_cache[key]
                candidate_status = "candidates_found" if callers else "no_matching_callers"
                if callers:
                    candidate_finding_count += 1
            else:
                unsupported_candidate_finding_count += 1

            if top == 0 or len(examples) < top:
                examples.append(
                    {
                        "run_index": run_index,
                        "result_index": result_index,
                        "rule_id": result.get("ruleId"),
                        "level": level,
                        "impact_level": impact_level,
                        "message": text,
                        "associated_files": paths,
                        "candidate_status": candidate_status,
                        "candidate_call_site_count": len(callers),
                        "candidate_call_sites": callers[:10],
                        "candidate_call_sites_truncated": len(callers) > 10,
                    }
                )
    file_summaries = [
        {"path": path, "associated_finding_count": sum(levels.values()), "levels": dict(levels)}
        for path, levels in files.items()
    ]
    file_summaries.sort(key=lambda item: (-item["associated_finding_count"], item["path"]))
    functions_by_file: dict[str, list[dict[str, Any]]] = {}
    for function in ranked_functions or []:
        functions_by_file.setdefault(function["path"], []).append(function)
    complete_paths: dict[tuple[int, str], list[str]] = {}
    impact_summaries: list[dict[str, Any]] = []
    for impact_level in sorted(impact_counts):
        review_files: list[dict[str, Any]] = []
        for path in sorted(impact_files[impact_level]):
            sources = sorted(impact_sources.get((impact_level, path), set()))
            dependency_path = None
            path_status = "unresolved_dependency"
            for source in sources:
                if impact_level == 1:
                    dependency_path = [source, path]
                else:
                    previous = complete_paths.get((impact_level - 1, source))
                    if previous is not None:
                        dependency_path = [*previous, path]
                if dependency_path is not None:
                    complete_paths[(impact_level, path)] = dependency_path
                    path_status = "complete_level_1_source_path"
                    break
            if dependency_path is None and sources:
                dependency_path = [sources[0], path]
                path_status = "missing_previous_level_path"
            functions = functions_by_file.get(path, [])
            best = min(functions, key=lambda item: item["rank"]) if functions else None
            review_files.append({
                "path": path,
                "scored_function_count": len(functions),
                "high_priority_function_count": sum(bool(item["high_priority"]) for item in functions),
                "function_matching_status": (
                    "matched_by_file" if functions else
                    "no_scorable_functions" if ranked_functions is not None else "not_requested"
                ),
                "representative_function": (
                    {**best, "score": round(best["score"], 4)} if best is not None else None
                ),
                "dependency_path_example": dependency_path,
                "dependency_path_status": path_status,
                "direct_source_count": len(sources),
            })
        review_files.sort(key=lambda item: (
            item["representative_function"]["rank"] if item["representative_function"] is not None else float("inf"),
            item["path"],
        ))
        impact_summaries.append({
            "impact_level": impact_level,
            "result_count": impact_counts[impact_level],
            "impacted_file_count": len(impact_files[impact_level]),
            "impacted_files": sorted(impact_files[impact_level]) if top == 0 else sorted(impact_files[impact_level])[:top],
            "impacted_files_truncated": top != 0 and len(impact_files[impact_level]) > top,
            "results_without_resolved_impacted_file": impact_unresolved[impact_level],
            "results_without_resolved_dependency": impact_edge_unresolved[impact_level],
            "review_files_without_complete_path": sum(
                item["dependency_path_status"] != "complete_level_1_source_path" for item in review_files
            ),
            "review_files": review_files if top == 0 else review_files[:top],
            "review_files_truncated": top != 0 and len(review_files) > top,
        })
    return {
        "status": "supplemental_only",
        "source": "Lattix SARIF 2.1.0",
        "escaped_underscore_repair_count": repairs,
        "warning": (
            "Invalid JSON underscore escapes were repaired in memory; the original was not changed."
            if repairs else None
        ),
        "total_results": total,
        "results_without_local_location": no_local_location,
        "results_with_call_candidates": candidate_finding_count,
        "results_with_unsupported_or_ambiguous_candidate_matching": unsupported_candidate_finding_count,
        "file_counts_are_associations_not_confirmed_sources": True,
        "results_without_impact_level": results_without_impact_level,
        "impact_levels": impact_summaries,
        "files": file_summaries if top == 0 else file_summaries[:top],
        "findings": examples,
        "findings_truncated": top != 0 and total > top,
    }
