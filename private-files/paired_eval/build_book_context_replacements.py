#!/usr/bin/env python3
"""Build narrow, book-only RuVoice phrase replacements from aligned contextual model evidence.

A rule is emitted only when RUAccent and the independent character model agree on a
dictionary-supported stress for every occurrence of the exact phrase in the book.
The target word must occur only once in each affected paragraph because the production
book-audit guard validates phrase targets at paragraph scope. Wordwise model fallbacks
are never eligible.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

VOWELS = set("аеёиоуыэюя")
WORD_RE = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)*'?", re.UNICODE)
FUNCTION_WORDS = {
    "а", "и", "но", "да", "или", "ли", "не", "ни", "бы", "же", "в", "во",
    "на", "над", "под", "с", "со", "к", "ко", "у", "о", "об", "от", "до",
    "из", "за", "по", "при", "для", "без", "через", "перед", "после",
    "между", "около", "вокруг", "как", "что", "чтобы", "если", "когда",
    "где", "кто", "то", "это", "вот", "там", "тут", "уже", "лишь", "ведь",
}
SPACE_RE = re.compile(r"[\s\u00a0\u202f\u2000-\u200a]+")


def norm(value: str) -> str:
    return re.sub(r"[^а-яё]", "", value.lower().replace("ё", "е"))


def position(value: Any) -> int | None:
    if value in (None, "", "null"):
        return None
    return int(value)


def positions(value: str) -> set[int]:
    return {int(item) for item in re.split(r"[,;]", value or "") if item.strip()}


def normalized_text(value: str) -> str:
    return SPACE_RE.sub(" ", value).strip()


def count_word(text: str, word: str) -> int:
    target = norm(word)
    return sum(1 for match in WORD_RE.finditer(text) if norm(match.group()) == target)


def marked_word(word: str, stress_position: int) -> str | None:
    vowels = [index for index, char in enumerate(word) if char.lower() in VOWELS]
    if stress_position < 0 or stress_position >= len(vowels):
        return None
    at = vowels[stress_position]
    return word[:at] + "+" + word[at:]


def dictionary_support(row: dict[str, str], target: int) -> bool:
    aot = positions(row.get("aot_stress_positions", ""))
    wikt = positions(row.get("wiktionary_stress_positions", ""))
    return (
        (aot == {target} and wikt == {target})
        or (aot == {target} and not wikt)
        or (wikt == {target} and not aot)
    )


def read_tsv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream, delimiter="\t"))


def _load_context_data(paired_path: Path):
    paired = json.loads(paired_path.read_text(encoding="utf-8"))
    segments_by_id: dict[int, dict[str, Any]] = {}
    paragraphs: dict[tuple[str, str], str] = {}
    contexts_by_paragraph: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    conflicting_paragraphs: set[tuple[str, str]] = set()

    for row in paired.get("segment_contexts", []):
        index = int(row["segment_index"])
        chapter = str(row.get("chapter", ""))
        paragraph = str(row.get("paragraph", ""))
        source = str(row.get("source_paragraph") or "")
        context = str(row.get("context") or "")
        key = (chapter, paragraph)
        if key in paragraphs and normalized_text(paragraphs[key]) != normalized_text(source):
            conflicting_paragraphs.add(key)
        else:
            paragraphs[key] = source
        segment = {
            "segment_index": index,
            "chapter": chapter,
            "paragraph": paragraph,
            "source_paragraph": source,
            "context": context,
        }
        segments_by_id[index] = segment
        contexts_by_paragraph[key].append(segment)
    return segments_by_id, paragraphs, contexts_by_paragraph, conflicting_paragraphs


def _occurrence_evidence(
    coord: tuple[int, int],
    expected_word: str,
    target: int,
    third: dict[tuple[int, int], dict[str, str]],
    quality: dict[tuple[int, int], dict[str, str]],
) -> dict[str, Any] | None:
    model_row = third.get(coord)
    quality_row = quality.get(coord)
    if model_row is None or quality_row is None:
        return None
    if model_row.get("prediction_mode") != "CONTEXTUAL_WINDOW":
        return None
    if norm(model_row.get("source_word", "")) != norm(expected_word):
        return None
    base = position(model_row.get("ruvoice_position", ""))
    ruaccent = position(model_row.get("ruaccent_position", ""))
    independent = position(model_row.get("third_model_position", ""))
    if ruaccent != target or independent != target:
        return None
    if quality_row.get("baseline_status") == "CONTEXTUAL_VARIANT_ACCEPTED":
        return None
    if not dictionary_support(quality_row, target):
        return None
    return {
        "baseline_position": base,
        "ruaccent_position": ruaccent,
        "third_model_position": independent,
        "aot_positions": quality_row.get("aot_stress_positions", ""),
        "wiktionary_positions": quality_row.get("wiktionary_stress_positions", ""),
        "quality_status": quality_row.get("baseline_status", ""),
    }


def _phrase_window(
    context: str,
    word_index: int,
    radius: int,
    expected_word: str,
    target: int,
) -> tuple[str, str, int] | None:
    text = normalized_text(context)
    tokens = list(WORD_RE.finditer(text))
    if word_index < 0 or word_index >= len(tokens):
        return None
    target_match = tokens[word_index]
    actual_word = target_match.group()
    if norm(actual_word) != norm(expected_word):
        return None
    first = max(0, word_index - radius)
    last = min(len(tokens) - 1, word_index + radius)
    token_count = last - first + 1
    if token_count < 3:
        return None

    phrase_start = tokens[first].start()
    phrase_end = tokens[last].end()
    raw_key = text[phrase_start:phrase_end]
    prefix = text[phrase_start:target_match.start()]
    suffix = text[target_match.end():phrase_end]
    prefix = prefix.lower()
    suffix = suffix.lower()
    key = raw_key.lower()
    # UploadedEpubPairedEvaluation.kt matches book phrase targets using words separated
    # only by Unicode whitespace. Reject punctuation/hyphens instead of emitting a rule
    # that the production phrase matcher or second-pass guard cannot recognize.
    if not re.fullmatch(r"[а-яё]+(?:\\s+[а-яё]+)+", key):
        return None
    phrase_tokens = list(WORD_RE.finditer(key))
    target_offset = word_index - first
    if len(phrase_tokens) != token_count or target_offset >= len(phrase_tokens):
        return None
    if any(not re.fullmatch(r"[а-яё]+", token.group()) for token in phrase_tokens):
        return None
    target_span = phrase_tokens[target_offset]
    marked = marked_word(target_span.group(), target)
    if marked is None:
        return None
    value = key[:target_span.start()] + marked + key[target_span.end():]

    # Do not emit constructs that Replacements.kt interprets as regex/mask syntax.
    if (
        not key
        or key.startswith(("~", "$", "#"))
        or any(char in key for char in ("*", ",", "="))
        or "+" in key
        or value.replace("+", "") != key
    ):
        return None
    if not prefix and not suffix:
        return None
    return key, value, target_offset


def _existing_replacements(path: Path | None) -> dict[str, str]:
    result: dict[str, str] = {}
    if path is None or not path.is_file():
        return result
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if sep and key.strip() and value.strip():
            result[key.strip().casefold()] = value.strip()
    return result


def _validate_phrase_everywhere(
    key: str,
    target_word: str,
    target_position: int,
    target_offset: int,
    paragraphs: dict[tuple[str, str], str],
    contexts_by_paragraph: dict[tuple[str, str], list[dict[str, Any]]],
    conflicting_paragraphs: set[tuple[str, str]],
    third: dict[tuple[int, int], dict[str, str]],
    quality: dict[tuple[int, int], dict[str, str]],
) -> tuple[bool, list[dict[str, Any]], str]:
    evidence_rows: list[dict[str, Any]] = []
    phrase_tokens = list(WORD_RE.finditer(key))
    if target_offset < 0 or target_offset >= len(phrase_tokens):
        return False, [], "invalid_phrase_target_offset"

    normalized_key = normalized_text(key).casefold()
    for paragraph_key, source_paragraph in paragraphs.items():
        source_text = normalized_text(source_paragraph)
        phrase_matches = list(re.finditer(re.escape(normalized_key), source_text, re.IGNORECASE))
        if not phrase_matches:
            continue
        if paragraph_key in conflicting_paragraphs:
            return False, [], "paragraph_source_text_conflict"
        if count_word(source_text, target_word) != 1:
            return False, [], "target_word_not_unique_in_paragraph"

        context_rows = contexts_by_paragraph.get(paragraph_key, [])
        for phrase_match in phrase_matches:
            occurrence_matches: list[dict[str, Any]] = []
            for segment in context_rows:
                context = normalized_text(str(segment["context"]))
                token_matches = list(WORD_RE.finditer(context))
                for context_match in re.finditer(re.escape(normalized_key), context, re.IGNORECASE):
                    first_token = sum(1 for token in token_matches if token.start() < context_match.start())
                    target_index = first_token + target_offset
                    if target_index >= len(token_matches):
                        continue
                    actual_word = token_matches[target_index].group()
                    if norm(actual_word) != norm(target_word):
                        continue
                    coord = (int(segment["segment_index"]), target_index)
                    evidence = _occurrence_evidence(coord, actual_word, target_position, third, quality)
                    if evidence is None:
                        continue
                    occurrence_matches.append({
                        "coord": coord,
                        "word": actual_word,
                        "chapter": segment["chapter"],
                        "paragraph": segment["paragraph"],
                        **evidence,
                    })
            if len(occurrence_matches) != 1:
                return False, [], "phrase_occurrence_not_uniquely_aligned"
            evidence_rows.append(occurrence_matches[0])

    if not evidence_rows:
        return False, [], "phrase_not_found_in_book"
    coords = [tuple(row["coord"]) for row in evidence_rows]
    if len(set(coords)) != len(coords):
        return False, [], "duplicate_phrase_occurrence_coordinate"
    return True, evidence_rows, ""


def build(
    *,
    paired_path: Path,
    quality_path: Path,
    third_model_path: Path,
    existing_replacements_path: Path | None,
    output_dir: Path,
) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    segments, paragraphs, contexts_by_paragraph, conflicting_paragraphs = _load_context_data(paired_path)
    quality_rows = read_tsv(quality_path)
    third_rows = read_tsv(third_model_path)
    quality = {
        (int(row["segment_index"]), int(row["word_index"])): row
        for row in quality_rows
    }
    third = {
        (int(row["segment_index"]), int(row["word_index"])): row
        for row in third_rows
    }
    existing = _existing_replacements(existing_replacements_path)

    exclusions = Counter()
    candidates: list[dict[str, Any]] = []
    for coord, model_row in third.items():
        segment_index, word_index = coord
        word = str(model_row.get("source_word", ""))
        key = norm(word)
        if model_row.get("prediction_mode") != "CONTEXTUAL_WINDOW":
            exclusions["not_contextual_model_evidence"] += 1
            continue
        if not re.fullmatch(r"[а-яё]+", key) or len([ch for ch in key if ch in VOWELS]) < 2:
            exclusions["not_multisyllabic_russian"] += 1
            continue
        if "ё" in word:
            exclusions["contains_yo"] += 1
            continue
        if key in FUNCTION_WORDS:
            exclusions["function_word"] += 1
            continue
        if coord not in quality:
            exclusions["missing_quality_evidence"] += 1
            continue
        quality_row = quality[coord]
        base = position(model_row.get("ruvoice_position", ""))
        target = position(model_row.get("ruaccent_position", ""))
        independent = position(model_row.get("third_model_position", ""))
        if target is None or independent != target or base == target:
            exclusions["models_do_not_confirm_a_new_stress"] += 1
            continue
        if quality_row.get("baseline_status") == "CONTEXTUAL_VARIANT_ACCEPTED":
            exclusions["already_accepted_contextual_variant"] += 1
            continue
        if not dictionary_support(quality_row, target):
            exclusions["dictionary_does_not_support_target"] += 1
            continue
        segment = segments.get(segment_index)
        if segment is None:
            exclusions["missing_segment_context"] += 1
            continue
        source_paragraph = str(segment.get("source_paragraph") or "")
        if not source_paragraph:
            exclusions["missing_source_paragraph"] += 1
            continue
        if count_word(source_paragraph, word) != 1:
            exclusions["target_word_not_unique_in_paragraph"] += 1
            continue
        candidates.append({
            "coord": coord,
            "word": word,
            "target": target,
            "segment": segment,
            "word_index": word_index,
        })

    rules: dict[str, dict[str, Any]] = {}
    conflicts: set[str] = set()
    for candidate in candidates:
        segment = candidate["segment"]
        chosen = None
        for radius in range(1, 5):
            window = _phrase_window(
                str(segment["context"]), candidate["word_index"], radius,
                candidate["word"], candidate["target"],
            )
            if window is None:
                continue
            key, value, target_offset = window
            canonical = key.casefold()
            if canonical in existing:
                if existing[canonical].casefold() == value.casefold():
                    exclusions["already_covered_by_existing_phrase_rule"] += 1
                else:
                    exclusions["conflicting_existing_phrase_rule"] += 1
                # Never evade an existing exact rule by generating a wider overlapping
                # phrase. It may be intentional or it may conflict with this inference.
                chosen = {"existing_rule": True}
                break
            if canonical in conflicts:
                continue
            if canonical in rules:
                if rules[canonical]["value"] != value or rules[canonical]["target_offset"] != target_offset:
                    conflicts.add(canonical)
                    rules.pop(canonical, None)
                    exclusions["generated_phrase_rule_conflict"] += 1
                    continue
                chosen = rules[canonical]
                break
            safe, occurrences, reason = _validate_phrase_everywhere(
                key, candidate["word"], candidate["target"], target_offset,
                paragraphs, contexts_by_paragraph, conflicting_paragraphs, third, quality,
            )
            if not safe:
                exclusions[reason] += 1
                continue
            chosen = {
                "key": key,
                "value": value,
                "target_word": candidate["word"].lower(),
                "target_position": candidate["target"],
                "target_offset": target_offset,
                "occurrences": occurrences,
            }
            rules[canonical] = chosen
            break
        if chosen is None:
            exclusions["no_safe_phrase_window"] += 1

    for key in conflicts:
        rules.pop(key, None)

    ordered = sorted(rules.values(), key=lambda row: (row["key"], row["target_word"]))
    rules_path = output_dir / "Book_Auto_Context_Replacements.txt"
    rules_path.write_text(
        "# Автоматические узкие правила только для этой книги.\n"
        "# Каждая фраза сверена по всем своим вхождениям; неоднозначные и конфликтные контексты не добавлены.\n"
        + "".join(f'{row["key"]} = {row["value"]}\n' for row in ordered),
        encoding="utf-8",
    )

    evidence_path = output_dir / "Book_Auto_Context_Replacements_Evidence.tsv"
    with evidence_path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream, delimiter="\t")
        writer.writerow([
            "phrase", "replacement", "target_word", "target_stress_position",
            "target_offset_in_phrase", "matched_occurrences", "ruvoice_wrong_occurrences",
            "chapters", "coordinates", "evidence",
        ])
        for row in ordered:
            occurrences = row["occurrences"]
            writer_wrong = sum(1 for item in occurrences if item["baseline_position"] != row["target_position"])
            chapters = sorted({str(item["chapter"]) for item in occurrences})
            coordinates = ";".join(f'{item["coord"][0]}:{item["coord"][1]}' for item in occurrences)
            evidence = ";".join(
                f'ruaccent={item["ruaccent_position"]},third={item["third_model_position"]},'
                f'aot={item["aot_positions"]},wikt={item["wiktionary_positions"]}'
                for item in occurrences
            )
            writer.writerow([
                row["key"], row["value"], row["target_word"], row["target_position"],
                row["target_offset"], len(occurrences), writer_wrong,
                ";".join(chapters), coordinates, evidence,
            ])

    summary = {
        "automatic_context_replacement_rules": len(ordered),
        "covered_phrase_occurrences": sum(len(row["occurrences"]) for row in ordered),
        "ruvoice_stress_changes_expected": sum(
            1 for row in ordered for item in row["occurrences"]
            if item["baseline_position"] != row["target_position"]
        ),
        "contextual_model_candidate_occurrences": len(candidates),
        "excluded_by_reason": dict(exclusions),
        "policy": (
            "Rules are emitted only when the occurrence has aligned contextual RUAccent and "
            "independent-model agreement, at least one unambiguous dictionary support pattern, "
            "and every exact phrase occurrence in the book resolves to the same target stress. "
            "The target word must occur once in its paragraph because the production overlay "
            "guard evaluates phrase targets at paragraph scope. Wordwise fallback rows are excluded."
        ),
        "warning": (
            "This is a conservative model-and-dictionary consensus filter, not a human gold standard. "
            "The second full production RuVoice pass is mandatory and will reject any unapproved "
            "stress or lexical change."
        ),
    }
    summary_path = output_dir / "Book_Auto_Context_Replacements_Summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        **summary,
        "rules_path": str(rules_path),
        "evidence_path": str(evidence_path),
        "summary_path": str(summary_path),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Build book-only context replacements from complete aligned model evidence.")
    parser.add_argument("--paired-json", type=Path, required=True)
    parser.add_argument("--quality-occurrences", type=Path, required=True)
    parser.add_argument("--third-model-occurrences", type=Path, required=True)
    parser.add_argument("--existing-replacements", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    result = build(
        paired_path=args.paired_json,
        quality_path=args.quality_occurrences,
        third_model_path=args.third_model_occurrences,
        existing_replacements_path=args.existing_replacements,
        output_dir=args.output_dir,
    )
    print("AUTO_CONTEXT_REPLACEMENTS=" + json.dumps(result, ensure_ascii=False, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
