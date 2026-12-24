import os
import json
import unittest

from analyze_understand import (
    aggregate_paths,
    function_start_reference,
    high_priority_cutoff,
    midrank_percentile,
    project_relative_path,
    score_functions,
)
from lattix_sarif import (
    location_path,
    repair_lattix_underscore_escapes,
    summarize_lattix_sarif,
)


class MidrankPercentileTests(unittest.TestCase):
    def test_tied_values_receive_their_midrank(self) -> None:
        self.assertEqual(midrank_percentile([1, 2, 2, 4], 2), 50.0)

    def test_empty_population_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            midrank_percentile([], 1)


class RankingTests(unittest.TestCase):
    def test_score_uses_weighted_metric_percentiles(self) -> None:
        functions = [
            {
                "name": "small",
                "path": "src/a.c",
                "start_line": 1,
                "metrics": {
                    "Cyclomatic": 1,
                    "CountLineCodeExe": 1,
                    "MaxNesting": 1,
                },
            },
            {
                "name": "large",
                "path": "src/b.c",
                "start_line": 2,
                "metrics": {
                    "Cyclomatic": 10,
                    "CountLineCodeExe": 10,
                    "MaxNesting": 10,
                },
            },
        ]

        ranked = score_functions(functions)

        self.assertEqual([item["name"] for item in ranked], ["large", "small"])
        self.assertEqual(ranked[0]["score"], 75.0)
        self.assertEqual(ranked[1]["score"], 25.0)
        self.assertEqual(
            ranked[0]["score_breakdown"],
            {
                "Cyclomatic": {
                    "percentile": 75.0,
                    "weight": 0.5,
                    "points": 37.5,
                },
                "CountLineCodeExe": {
                    "percentile": 75.0,
                    "weight": 0.3,
                    "points": 22.5,
                },
                "MaxNesting": {
                    "percentile": 75.0,
                    "weight": 0.2,
                    "points": 15.0,
                },
            },
        )

    def test_high_priority_cutoff_includes_ties_at_boundary(self) -> None:
        ranked = [
            {"score": 90.0},
            {"score": 80.0},
            {"score": 80.0},
            {"score": 60.0},
            {"score": 40.0},
            {"score": 20.0},
        ]

        self.assertEqual(high_priority_cutoff(ranked), 80.0)

    def test_path_aggregates_count_all_boundary_ties(self) -> None:
        ranked = [
            {"score": score, "path": "src/a.c"}
            for score in (90.0, 80.0, 80.0, 60.0, 40.0, 20.0)
        ]
        cutoff = high_priority_cutoff(ranked)

        files, directories = aggregate_paths(ranked, 0, cutoff)

        self.assertEqual(files[0]["high_priority_function_count"], 3)
        root = next(item for item in directories if item["path"] == ".")
        self.assertEqual(root["high_priority_function_count"], 3)


class UnderstandReferenceTests(unittest.TestCase):
    def test_define_is_used_when_begin_reference_is_unavailable(self) -> None:
        define_ref = object()

        class FakeEntity:
            def ref(self, name: str) -> object | None:
                return define_ref if name == "Define" else None

        reference, kind = function_start_reference(FakeEntity())

        self.assertIs(reference, define_ref)
        self.assertEqual(kind, "Define")

    def test_begin_reference_is_preferred(self) -> None:
        begin_ref = object()

        class FakeEntity:
            def ref(self, name: str) -> object | None:
                return begin_ref if name == "Begin" else None

        reference, kind = function_start_reference(FakeEntity())

        self.assertIs(reference, begin_ref)
        self.assertEqual(kind, "Begin")

    def test_source_path_is_relative_to_explicit_root(self) -> None:
        class FakeFile:
            def longname(self) -> str:
                return os.path.join("C:\\", "repo", "src", "module.c")

        self.assertEqual(
            project_relative_path(FakeFile(), os.path.abspath("C:\\repo")),
            "src/module.c",
        )

    def test_source_outside_root_is_rejected(self) -> None:
        class FakeFile:
            def longname(self) -> str:
                return os.path.join("C:\\", "external", "module.c")

        self.assertIsNone(
            project_relative_path(FakeFile(), os.path.abspath("C:\\repo"))
        )


class LattixSarifTests(unittest.TestCase):
    def test_repairs_only_invalid_underscore_escapes_in_strings(self) -> None:
        original = r'{"invalid":"a\_b","valid":"a\\_b"}'
        repaired, count = repair_lattix_underscore_escapes(original)

        self.assertEqual(count, 1)
        self.assertEqual(json.loads(repaired), {"invalid": "a\\_b", "valid": "a\\_b"})

    def test_unrelated_invalid_escape_is_not_repaired(self) -> None:
        repaired, count = repair_lattix_underscore_escapes(r'{"value":"\q"}')

        self.assertEqual(count, 0)
        with self.assertRaises(json.JSONDecodeError):
            json.loads(repaired)

    def test_location_with_base_id_is_not_guessed(self) -> None:
        location = {
            "physicalLocation": {
                "artifactLocation": {"uri": "src/a.c", "uriBaseId": "ROOT"}
            }
        }
        self.assertIsNone(location_path(location, os.path.abspath("C:\\repo")))

    def test_multiple_locations_are_associations_not_candidate_matches(self) -> None:
        location = {
            "physicalLocation": {
                "artifactLocation": {"uri": "src/a.c"}
            }
        }
        document = {
            "runs": [{
                "results": [{
                    "level": "error",
                    "message": {"text": "Invoke : strlen"},
                    "locations": [location, location],
                }]
            }]
        }

        class FakeDb:
            def lookup(self, *args: object) -> None:
                raise AssertionError("ambiguous locations must not trigger caller matching")

        result = summarize_lattix_sarif(
            FakeDb(), document, 1, os.path.abspath("C:\\repo"), 25
        )

        self.assertEqual(result["files"][0]["associated_finding_count"], 1)
        self.assertEqual(result["escaped_underscore_repair_count"], 1)
        self.assertEqual(result["results_with_call_candidates"], 0)
        self.assertEqual(result["findings"][0]["candidate_status"], "unsupported_or_ambiguous_location")

    def test_single_file_invoke_returns_candidate_call_sites(self) -> None:
        class FakeFile:
            def longname(self) -> str:
                return os.path.join("C:\\", "repo", "src", "a.c")

        class FakeCaller:
            def longname(self) -> str:
                return "caller"

        class FakeRef:
            def file(self) -> FakeFile:
                return FakeFile()

            def ent(self) -> FakeCaller:
                return FakeCaller()

            def line(self) -> int:
                return 42

        class FakeEntity:
            def name(self) -> str:
                return "strlen"

            def refs(self, kind: str) -> list[FakeRef]:
                return [FakeRef()]

        class FakeDb:
            def lookup(self, pattern: object, kind: str) -> list[FakeEntity]:
                return [FakeEntity()]

        document = {
            "runs": [{
                "results": [{
                    "level": "error",
                    "message": {"text": "Invoke : strlen"},
                    "locations": [{
                        "physicalLocation": {"artifactLocation": {"uri": "src/a.c"}}
                    }],
                }]
            }]
        }

        result = summarize_lattix_sarif(
            FakeDb(), document, 0, os.path.abspath("C:\\repo"), 25
        )

        self.assertEqual(result["results_with_call_candidates"], 1)
        self.assertEqual(
            result["findings"][0]["candidate_call_sites"],
            [{"function": "caller", "line": 42}],
        )


if __name__ == "__main__":
    unittest.main()
