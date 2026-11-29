from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path

import package_ruvoice_import as package


class PackageRuVoiceImportTests(unittest.TestCase):
    def make_fixture(self, root: Path, coverage: float = 100.0):
        book = root / "Test Book.epub"
        book.write_bytes(b"not-in-the-zip")
        quality = root / "quality"
        quality.mkdir()
        (quality / "WholeBook_RuVoice_Quality_Summary.json").write_text(
            json.dumps({
                "tokens_from_ruvoice": 100,
                "occurrences_in_quality_ledger": 100,
                "ledger_coverage_percent": coverage,
                "unique_wordforms": 45,
                "non_russian_or_special_occurrences": 3,
                "manual_book_override_count": 1,
                "automatic_book_override_count": 2,
                "total_book_override_count": 3,
            }),
            encoding="utf-8",
        )
        (quality / "Book_Importable_Stress_Overrides.txt").write_text(
            "# comments\n"
            "замок зам+ок\n"
            "биополя биопол+я\n",
            encoding="utf-8",
        )
        (quality / "Book_Unresolved_OOV_Review.txt").write_text(
            "# not importable\nrareword раре+ворд\n",
            encoding="utf-8",
        )
        with (quality / "WholeBook_RuVoice_AllOccurrences.tsv").open("w", encoding="utf-8-sig") as stream:
            stream.write(
                "baseline_status\treviewed_status\tsource_form\truvoice_output\treviewed_output\t"
                "context\tsegment_index\tword_index\n"
            )
            for index in range(100):
                stream.write(
                    f"BOTH_MATCH_AOT_WIKT\tBOTH_MATCH_AOT_WIKT\tпример\tпри+мер\tпри+мер\t"
                    f"Контекст примера {index}\t{index}\t0\n"
                )
        (quality / "WholeBook_RuVoice_UniqueWords.tsv").write_text(
            "priority_status\tword\tbook_frequency\tsample_contexts\n"
            "BOTH_MATCH_AOT_WIKT\tпример\t100\tКонтекст примера\n",
            encoding="utf-8-sig",
        )
        replacements = root / "replacements.txt"
        replacements.write_text(
            "# book-only\n"
            "сети значений = с+ети значений\n",
            encoding="utf-8",
        )
        return book, quality, replacements

    def make_third_model_fixture(self, root: Path, *, coverage: float = 100.0, missing: int = 0):
        third = root / "third-model"
        third.mkdir()
        (third / "Book_Third_Model_Summary.json").write_text(
            json.dumps({
                "model": "ruaccent-predictor 1.2.0",
                "all_book_segments": 20,
                "segments": 20,
                "expected_multisyllabic_occurrences": 150,
                "aligned_multisyllabic_occurrences": 150 - missing,
                "contextual_multisyllabic_occurrences": 120 - missing,
                "wordwise_fallback_multisyllabic_occurrences": 30,
                "contextual_multisyllabic_occurrence_coverage_percent": round(100 * (120 - missing) / 150, 4),
                "missing_multisyllabic_occurrences": missing,
                "multisyllabic_occurrence_coverage_percent": coverage,
                "all_segments_mode": True,
                "third_model_disagreement_occurrences": 12,
                "unique_disagreement_groups": 5,
                "auto_override_summary": {
                    "confirmed_wordforms": 2,
                    "repeated_oov_review_wordforms": 1,
                },
            }),
            encoding="utf-8",
        )
        reports = {
            "Book_Third_Model_AllOccurrences.tsv": "segment_index\tword_index\n0\t0\n",
            "Book_Third_Model_Disagreements.tsv": "word\truvoice_position\nпример\t0\n",
            "Book_Three_Model_Confirmed_Overrides.txt": "пример прим+ер\n",
            "Book_Three_Model_OOV_Review.txt": "редкое р+едкое\n",
            "Book_Three_Model_Override_Evidence.tsv": "tier\tword\nONE_DICTIONARY_PLUS_TWO_MODELS\tпример\n",
            "Book_Three_Model_Override_Summary.json": json.dumps({"confirmed_wordforms": 2}, ensure_ascii=False) + chr(10),
        }
        for name, text in reports.items():
            (third / name).write_text(text, encoding="utf-8")
        return third

    def test_package_contains_import_lists_full_occurrence_ledger_and_summary(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            book, quality, replacements = self.make_fixture(root)
            output = root / "result.zip"
            summary = package.package(
                book_path=book, quality_dir=quality,
                replacements_path=replacements, output=output,
            )
            self.assertEqual(summary["ledger_coverage_percent"], 100.0)
            self.assertEqual(summary["stress_entries"], 2)
            self.assertEqual(summary["replacement_rules"], 1)
            with zipfile.ZipFile(output) as archive:
                names = set(archive.namelist())
                self.assertEqual(len(names), 6)
                self.assertNotIn(book.name, names)
                self.assertIn("WholeBook_RuVoice_AllOccurrences.tsv", names)
                self.assertIn("WholeBook_RuVoice_UniqueWords.tsv", names)
                ledger = archive.read("WholeBook_RuVoice_AllOccurrences.tsv").decode("utf-8-sig")
                self.assertEqual(len(ledger.splitlines()) - 1, 100)
                self.assertIn("Контекст примера 99", ledger)
                stress_name = next(x for x in names if x.endswith("_Stress.txt"))
                replacements_name = next(x for x in names if x.endswith("_Replacements.txt"))
                stress_text = archive.read(stress_name).decode("utf-8")
                replacements_text = archive.read(replacements_name).decode("utf-8")
                self.assertIn("замок зам+ок", stress_text)
                self.assertIn("сети значений = с+ети значений", replacements_text)
                report = json.loads(archive.read("Book_Quality_Summary.json"))
                self.assertEqual(report["occurrences_in_full_context_ledger"], 100)
                self.assertEqual(report["total_imported_stress_overrides"], 2)
                self.assertNotIn("context", report)

    def test_package_includes_full_third_model_evidence_and_oov_review(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            book, quality, replacements = self.make_fixture(root)
            third = self.make_third_model_fixture(root)
            output = root / "result.zip"
            result = package.package(
                book_path=book, quality_dir=quality,
                replacements_path=replacements, output=output,
                third_model_dir=third,
            )
            with zipfile.ZipFile(output) as archive:
                names = set(archive.namelist())
                self.assertEqual(len(names), 13)
                self.assertIn("Third_Model_AllOccurrences.tsv", names)
                self.assertIn("Three_Model_OOV_Review.txt", names)
                self.assertIn("Three_Model_Override_Evidence.tsv", names)
                report = json.loads(archive.read("Book_Quality_Summary.json"))
                self.assertEqual(
                    report["third_model_audit"]["multisyllabic_occurrence_coverage_percent"],
                    100.0,
                )
                self.assertEqual(report["third_model_audit"]["confirmed_override_wordforms"], 2)
                self.assertEqual(report["third_model_audit"]["contextual_multisyllabic_occurrences"], 120)
                self.assertEqual(report["third_model_audit"]["wordwise_fallback_multisyllabic_occurrences"], 30)
                self.assertEqual(
                    report["third_model_audit"]["contextual_multisyllabic_occurrence_coverage_percent"],
                    80.0,
                )
                self.assertIn("не нормативный эталон", report["third_model_audit"]["note"].lower())

    def test_package_includes_contextual_replacement_evidence_and_summary(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            book, quality, replacements = self.make_fixture(root)
            third = self.make_third_model_fixture(root)
            context = root / "context-replacements"
            context.mkdir()
            (context / "Book_Auto_Context_Replacements_Summary.json").write_text(
                json.dumps({
                    "automatic_context_replacement_rules": 1,
                    "covered_phrase_occurrences": 2,
                    "excluded_by_reason": {"wordwise_fallback": 3},
                    "policy": "Only complete contextual phrase evidence.",
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            (context / "Book_Auto_Context_Replacements_Evidence.tsv").write_text(
                "phrase\treplacement\ttarget_word\tmatched_occurrences\n"
                "старый замок стоит\tстарый зам+ок стоит\tзамок\t2\n",
                encoding="utf-8",
            )
            output = root / "result.zip"
            result = package.package(
                book_path=book,
                quality_dir=quality,
                replacements_path=replacements,
                output=output,
                third_model_dir=third,
                context_replacements_dir=context,
            )
            self.assertEqual(result["replacement_rules"], 1)
            with zipfile.ZipFile(output) as archive:
                names = set(archive.namelist())
                self.assertEqual(len(names), 15)
                self.assertIn("Context_Replacement_Evidence.tsv", names)
                self.assertIn("Context_Replacement_Summary.json", names)
                report = json.loads(archive.read("Book_Quality_Summary.json"))
                self.assertEqual(report["automatic_context_replacement_rules"], 1)
                self.assertEqual(report["context_replacement_phrase_occurrences"], 2)
                self.assertIn("wordwise_fallback", report["context_replacement_exclusions"])

    def test_package_rejects_context_evidence_without_both_report_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            book, quality, replacements = self.make_fixture(root)
            context = root / "context-replacements"
            context.mkdir()
            (context / "Book_Auto_Context_Replacements_Summary.json").write_text(
                json.dumps({"automatic_context_replacement_rules": 0}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(FileNotFoundError, "контекстных"):
                package.package(
                    book_path=book,
                    quality_dir=quality,
                    replacements_path=replacements,
                    output=root / "result.zip",
                    context_replacements_dir=context,
                )

    def test_package_refuses_inconsistent_contextual_and_wordwise_model_totals(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            book, quality, replacements = self.make_fixture(root)
            third = self.make_third_model_fixture(root)
            summary_path = third / "Book_Third_Model_Summary.json"
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            summary["wordwise_fallback_multisyllabic_occurrences"] = 31
            summary_path.write_text(json.dumps(summary), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "контекстное/пословное"):
                package.package(
                    book_path=book,
                    quality_dir=quality,
                    replacements_path=replacements,
                    output=root / "result.zip",
                    third_model_dir=third,
                )

    def test_package_refuses_incomplete_third_model_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            book, quality, replacements = self.make_fixture(root)
            third = self.make_third_model_fixture(root, coverage=99.0, missing=1)
            with self.assertRaisesRegex(ValueError, "без полного отчёта третьей модели"):
                package.package(
                    book_path=book, quality_dir=quality,
                    replacements_path=replacements, output=root / "result.zip",
                    third_model_dir=third,
                )

    def test_package_refuses_a_ledger_that_does_not_match_the_summary(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            book, quality, replacements = self.make_fixture(root)
            ledger = quality / "WholeBook_RuVoice_AllOccurrences.tsv"
            ledger.write_text(
                "baseline_status\treviewed_status\tsource_form\truvoice_output\treviewed_output\t"
                "context\tsegment_index\tword_index\n"
                "BOTH_MATCH_AOT_WIKT\tBOTH_MATCH_AOT_WIKT\tпример\tпри+мер\tпри+мер\t"
                "Контекст\t0\t0\n",
                encoding="utf-8-sig",
            )
            with self.assertRaisesRegex(ValueError, "не совпадает со сводкой"):
                package.package(
                    book_path=book, quality_dir=quality,
                    replacements_path=replacements, output=root / "result.zip",
                )

    def test_package_refuses_incomplete_occurrence_coverage(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            book, quality, replacements = self.make_fixture(root, coverage=99.0)
            with self.assertRaisesRegex(ValueError, "100%"):
                package.package(
                    book_path=book, quality_dir=quality,
                    replacements_path=replacements, output=root / "result.zip",
                )

    def test_stress_conflict_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            book, quality, replacements = self.make_fixture(root)
            (quality / "Book_Importable_Stress_Overrides.txt").write_text(
                "замок зам+ок\nзамок з+амок\n", encoding="utf-8"
            )
            with self.assertRaisesRegex(ValueError, "конфликтующая"):
                package.package(
                    book_path=book, quality_dir=quality,
                    replacements_path=replacements, output=root / "result.zip",
                )

    def test_replacement_must_not_change_visible_spelling(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            book, quality, replacements = self.make_fixture(root)
            replacements.write_text("кафе = кафэ\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "только добавлять"):
                package.package(
                    book_path=book, quality_dir=quality,
                    replacements_path=replacements, output=root / "result.zip",
                )


if __name__ == "__main__":
    unittest.main()
