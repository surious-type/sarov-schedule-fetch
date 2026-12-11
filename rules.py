"""Personal exclusions. Normalization adapted from retr0-pm under MIT."""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

CONFIG = json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))
RULES_VERSION = CONFIG["version"]


def normalize_subject(value: str) -> str:
    text = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    text = text.translate(str.maketrans("", "", "«»„“”\"'‘’\u00ad\u200b"))
    text = re.sub(r"(?<=\w)-\s+(?=\w)", "-", text)
    text = " ".join(text.split()).strip(" .,;:")
    text = re.sub(r"\s*\(?\b(?:online|онлайн)\b\)?$", "", text).strip()
    text = re.sub(r"^спец(?:\.\s*|\s+)семинар\b", "спецсеминар", text)
    text = re.sub(r"^спецсеминар\s*[:–—-]\s*", "спецсеминар ", text)
    return re.sub(
        r"\s*\((?:лекция|семинар|практика|практическое занятие|лабораторная|зачет|экзамен)\)\s*$",
        "", text,
    ).strip(" .,;:")


EXCLUDED = {
    normalize_subject(variant): title
    for title, aliases in CONFIG["exclusions"].items()
    for variant in [title, *aliases]
}


@dataclass(frozen=True)
class RuleDecision:
    include: bool
    reason: str | None


def apply_skt225_rules(subject: str) -> RuleDecision:
    title = EXCLUDED.get(re.sub(r"^спецкурс\s+", "", normalize_subject(subject)))
    return RuleDecision(title is None, f"Дисциплина не назначена: {title}" if title else None)


def slot_hold(start: str, subject: str) -> str | None:
    for item in CONFIG.get("held_slots", []):
        if item["start"] == start and normalize_subject(item["subject"]) == normalize_subject(subject):
            return item["reason"]
    return None
