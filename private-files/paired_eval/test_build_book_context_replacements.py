from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import build_book_context_replacements as builder


class BookContextReplacementTests(unittest.TestCase):
    def make_inputs(self, root: Path, occurrences: list[dict], *, existing: str = ""):
        paired = root / "paired.json"
        quality_path = root / "quality.tsv"
        third_path = root / "third.tsv"
        existing_path = root / "existing.txt"
        segments = []
        quality_rows = []
        third_rows = []
        for item in occurrences:
            segments.append({
                "segment_index": item["segment"],
                "chapter": "Глава 1",
                "paragraph": str(item["paragraph"]),
                "part": 0,
                "context": item.get("context", "Старый замок стоит рядом."),
                "source_paragraph": item.get("source_paragraph", "Старый замок стоит рядом."),
            })
            quality_rows.append({
                "segment_index": str(item["segment"]),
                "word_index": str(item.get("word_index", 1)),
                "baseline_status": item.get("status", "RUVOICE_DIFFERS_RUACCENT_AND_BOTH_DICTS_AGREE"),
                "aot_stress_positions": item.get("aot", "1"),
                "wiktionary_stress_positions": item.get("wikt", "1"),
            })
            third_rows.append({
                "segment_index": str(item["segment"]),
                "word_index": str(item.get("word_index", 1)),
                "source_word": item.get("word", "замок"),
                "ruvoice_output": item.get("ruvoice", "за́мок"),
                "ruvoice_position": item.get("base", "0"),
                "ruaccent_output": item.get("ruaccent", "замо́к"),
                "ruaccent_position": item.get("ruaccent_position", "1"),
                "third_model_output": item.get("third", "замо'к"),
                "third_model_position": item.get("third_position", "1"),
                "context": item.get("context", "Старый замок стоит рядом."),
                "prediction_mode": item.get("prediction_mode", "CONTEXTUAL_WINDOW"),
            })
        paired.write_text(json.dumps({"segment_contexts": segments}, ensure_ascii=False), encoding="utf-8")
        self.write_tsv(quality_path, quality_rows)
        self.write_tsv(third_path, third_rows)
        existing_path.write_text(existing, encoding="utf-8")
        return paired, quality_path, third_path, existing_path

    @staticmethod
    def write_tsv(path: Path, rows: list[dict[str, str]]) -> None:
        import csv
        columns = list(rows[0]) if rows else []
        with path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=columns, delimiter="\t")
            writer.writeheader()
            writer.writerows(rows)

    def run_builder(self, root: Path, occurrences: list[dict], *, existing: str = ""):
        paired, quality, third, existing_path = self.make_inputs(root, occurrences, existing=existing)
        return builder.build(
            paired_path=paired,
            quality_path=quality,
            third_model_path=third,
            existing_replacements_path=existing_path,
            output_dir=root / "output",
        )

    def test_generates_a_narrow_phrase_replacement_from_two_contextual_models_and_dictionary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = self.run_builder(root, [{"segment": 0, "paragraph": 1}])
            lines = Path(result["rules_path"]).read_text(encoding="utf-8").splitlines()
            rules = [line for line in lines if line and not line.startswith("#")]
            self.assertEqual(rules, ["старый замок стоит = старый зам+ок стоит"])
            self.assertEqual(result["automatic_context_replacement_rules"], 1)
            self.assertEqual(result["covered_phrase_occurrences"], 1)
            evidence = Path(result["evidence_path"]).read_text(encoding="utf-8-sig")
            self.assertIn("зам+ок", evidence)

    def test_one_rule_covers_every_matching_occurrence_across_paragraphs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = self.run_builder(root, [
                {"segment": 0, "paragraph": 1},
                {"segment": 1, "paragraph": 2},
            ])
            lines = [
                line for line in Path(result["rules_path"]).read_text(encoding="utf-8").splitlines()
                if line and not line.startswith("#")
            ]
            self.assertEqual(lines, ["старый замок стоит = старый зам+ок стоит"])
            self.assertEqual(result["covered_phrase_occurrences"], 2)
            self.assertEqual(result["ruvoice_stress_changes_expected"], 2)

    def test_rejects_phrase_when_an_occurrence_has_conflicting_model_stress(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = self.run_builder(root, [
                {"segment": 0, "paragraph": 1},
                {"segment": 1, "paragraph": 2, "third_position": "0", "third": "за'мок"},
            ])
            self.assertEqual(result["automatic_context_replacement_rules"], 0)
            self.assertEqual(result["covered_phrase_occurrences"], 0)
            self.assertEqual(Path(result["rules_path"]).read_text(encoding="utf-8").count(" = "), 0)

    def test_rejects_target_word_that_is_not_unique_in_its_paragraph(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            phrase = "Старый замок стоит рядом, а другой замок далеко."
            result = self.run_builder(root, [{
                "segment": 0,
                "paragraph": 1,
                "context": "Старый замок стоит рядом.",
                "source_paragraph": phrase,
            }])
            self.assertEqual(result["automatic_context_replacement_rules"], 0)
            self.assertGreater(
                result["excluded_by_reason"].get("target_word_not_unique_in_paragraph", 0), 0
            )

    def test_rejects_phrase_windows_with_punctuation_between_words(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = self.run_builder(root, [{
                "segment": 0,
                "paragraph": 1,
                "context": "Старый замок — стоит рядом.",
                "source_paragraph": "Старый замок — стоит рядом.",
            }])
            self.assertEqual(result["automatic_context_replacement_rules"], 0)
            self.assertEqual(Path(result["rules_path"]).read_text(encoding="utf-8").count(" = "), 0)

    def test_never_uses_wordwise_fallback_as_contextual_phrase_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = self.run_builder(root, [{
                "segment": 0,
                "paragraph": 1,
                "prediction_mode": "WORDWISE_FALLBACK",
            }])
            self.assertEqual(result["automatic_context_replacement_rules"], 0)
            self.assertGreater(
                result["excluded_by_reason"].get("not_contextual_model_evidence", 0), 0
            )

    def test_requires_dictionary_support_for_the_consensus_stress(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = self.run_builder(root, [{
                "segment": 0,
                "paragraph": 1,
                "aot": "0",
                "wikt": "0",
            }])
            self.assertEqual(result["automatic_context_replacement_rules"], 0)
            self.assertGreater(
                result["excluded_by_reason"].get("dictionary_does_not_support_target", 0), 0
            )

    def test_rejects_dictionary_sources_that_both_contain_competing_stress_variants(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = self.run_builder(root, [{
                "segment": 0, "paragraph": 1, "aot": "0,1", "wikt": "0,1",
            }])
            self.assertEqual(result["automatic_context_replacement_rules"], 0)
            self.assertGreater(
                result["excluded_by_reason"].get("dictionary_does_not_support_target", 0), 0
            )

    def test_does_not_emit_a_duplicate_of_an_existing_phrase_rule(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = self.run_builder(
                root,
                [{"segment": 0, "paragraph": 1}],
                existing="старый замок стоит = старый зам+ок стоит\n",
            )
            self.assertEqual(result["automatic_context_replacement_rules"], 0)
            self.assertEqual(
                result["excluded_by_reason"].get("already_covered_by_existing_phrase_rule", 0), 1
            )

    def test_does_not_bypass_a_conflicting_existing_phrase_rule_with_a_wider_phrase(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = self.run_builder(
                root,
                [{"segment": 0, "paragraph": 1}],
                existing="старый замок стоит = старый з+амок стоит\n",
            )
            self.assertEqual(result["automatic_context_replacement_rules"], 0)
            self.assertGreater(
                result["excluded_by_reason"].get("conflicting_existing_phrase_rule", 0), 0
            )
            self.assertEqual(
                Path(result["rules_path"]).read_text(encoding="utf-8").count(" = "), 0
            )

    def test_allows_ruvoice_unmarked_baseline_when_both_contextual_models_and_dictionary_agree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = self.run_builder(root, [{
                "segment": 0, "paragraph": 1, "base": "",
                "ruvoice": "замок",
            }])
            self.assertEqual(result["automatic_context_replacement_rules"], 1)
            self.assertEqual(result["covered_phrase_occurrences"], 1)

    def test_rejects_non_russian_phrase_tokens_that_cannot_be_used_as_literal_book_rule(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = self.run_builder(root, [{
                "segment": 0,
                "paragraph": 1,
                "word": "замок",
                "context": "Old замок стоит рядом.",
                "source_paragraph": "Old замок стоит рядом.",
                "word_index": 1,
            }])
            self.assertEqual(result["automatic_context_replacement_rules"], 0)


if __name__ == "__main__":
    unittest.main()
