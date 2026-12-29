import unittest
import json
import tempfile
from pathlib import Path
from contextlib import redirect_stderr
from io import StringIO
from collections import Counter
from unittest.mock import AsyncMock, patch

from benchmark.config import Config
from benchmark.query import retrieve_and_answer
from benchmark.run import build_config, parse_args
from scripts.compare_retrieval import measure, replay, summarize, token_f1
from scripts.legacy_normalizer import normalize_answer_for_question as historical


class Controls(unittest.IsolatedAsyncioTestCase):
    async def test_no_question_based_substitutions(self):
        q = "What city was John in before traveling to Chicago?"
        cases = [
            (q, "John traveled from Boston to Chicago.", "Boston"),
            (q, "John traveled from Miami to Chicago.", "Miami"),
            (q, "John traveled from Paris to Rome.", "Paris"),
            (q, "Chicago", "Unknown"),
            (q, "", "Unknown"),
            (q, "", "Seattle or Boston"),
            (q, "Seattle was ruled out. John left Boston for Chicago.", "Boston"),
            (q, "Mary left Seattle. John left Boston for Chicago.", "Boston"),
            (q, "John left Boston. John also left Seattle.", "Conflicting evidence"),
            (q, "John left Seattle for Chicago.", "Seattle"),
            (q.replace("John", "Jane"), "Jane left Austin for Chicago.", "Austin"),
            (q.replace("Chicago", "Dublin"), "John left Madrid for Dublin.", "Madrid"),
        ]
        self.assertEqual(historical(q, "Boston", cases[0][1])[0], "Seattle")
        for question, context, raw in cases:
            with self.subTest(context=context, raw=raw):
                client = AsyncMock()
                client.get_context.return_value = (
                    [{"id": 1, "summary": context}] if context else []
                )
                model = AsyncMock()
                model.generate.return_value = raw
                answer, _, _, trace = await retrieve_and_answer(
                    client, model, Config(), "fixture", question
                )
                self.assertEqual(answer, raw)
                self.assertIsNone(trace)

    async def test_routed_hints_are_opt_in(self):
        for flags, enabled in [
            ([], False),
            (["--question-hints"], True),
            (["--supplement-hints-only"], True),
        ]:
            cfg = build_config(
                parse_args(
                    ["--route", "--rerank", "--supplement-multi-query", "1", *flags]
                )
            )
            client = AsyncMock()
            client.get_context.return_value = []
            model = AsyncMock()
            model.generate.return_value = "unknown"
            with (
                patch(
                    "benchmark.query.deterministic_hint_queries",
                    return_value=["typed hint"],
                ) as hints,
                patch("benchmark.query.expand_query", return_value=[]),
            ):
                await retrieve_and_answer(client, model, cfg, "fixture", "Which city?")
                self.assertEqual(hints.called, enabled)
                self.assertEqual(client.get_context.await_count, 1 + int(enabled))

    def test_metrics_keep_regressions_and_unlabeled_rows(self):
        c = Counter()
        measure(c, {"a", "b"}, {"a"}, "x", "y", "x")
        measure(c, set(), set(), "x", "y", "y")
        result = summarize(c)
        self.assertEqual(result["recall"], 0.5)
        self.assertEqual(result["labeled_questions"], 1)
        self.assertEqual(result["regressions"], 1)
        self.assertEqual(result["corrections"], 1)
        self.assertEqual(result["normalized_accuracy"], 0.5)

    def test_replay_does_not_infer_missing_recall_or_accept_inconsistent_answers(self):
        row = {
            "category_int": 1,
            "generated_answer": "Seattle",
            "ground_truth": "Boston",
            "score": 0,
            "error": None,
            "answer_trace": {
                "answer_normalization": {"before": "Boston", "after": "Seattle"}
            },
        }
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "fixture.json"
            path.write_text(json.dumps({"per_question": [row]}))
            metrics = replay(path)["paired_answers"]
            self.assertEqual(metrics["regressions"], 1)
            self.assertIsNone(metrics["recall"])
            row["generated_answer"] = "Miami"
            path.write_text(json.dumps({"per_question": [row]}))
            with self.assertRaises(ValueError):
                replay(path)

    def test_rejects_inactive_hints_and_output_collisions_before_model_calls(self):
        with redirect_stderr(StringIO()):
            for flags in [
                ["--question-hints"],
                ["--output", str(Path(__file__).resolve())],
                ["--strategy", "both", "--output", "duplicate.json"],
            ]:
                with self.assertRaises(SystemExit):
                    parse_args(flags)

    def test_partial_credit_counts_each_gold_token_once(self):
        self.assertEqual(token_f1("Boston Boston departing", "Boston"), 0.5)
        self.assertEqual(token_f1("", ""), 0)
