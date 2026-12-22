"""The name a person reads for a model.

A model is shown by the label the room holds for it. Some rooms hold no name
of their own for a model, only a grade the picker used to print ("Balanced",
"Fast (cheapest)"): for those the name is the model's own, read off its id
(`vertex_ai/claude-sonnet-4-5` reads "Claude Sonnet 4.5"). The stored label
is never changed by this: the model gateway names a model from it
(`model_providers.gateway_model_name`), and the grade stays on the row for
the code that sorts by it.
"""

from __future__ import annotations

import re

# The grades a label may be made of and nothing else.
_GRADE_WORDS = frozenset({"best", "balanced", "fast", "cheapest", "most", "expensive"})
# What a cloud puts in front of a model's own id, and after it.
_PUBLISHER_PREFIX = re.compile(r"^(?:[a-z]{2,6}\.)?(?:anthropic|google|meta|mistral|amazon|cohere|openai|ai21)\.")
_VERSION_SUFFIX = re.compile(r"(?:-v\d+(?::\d+)?|:\d+)$")
_DATE_SUFFIX = re.compile(r"[-@]\d{8}$")
# Words written in capitals, not as a title.
_UPPER = frozenset({"gpt", "ai", "oss"})


def is_grade(label: str, family: str | None = None) -> bool:
    """Whether `label` says only a grade ("Balanced", "Fast (cheapest)",
    "Claude, Balanced"), with or without the model's family in front."""
    words = [word for word in re.split(r"[^a-z]+", label.lower()) if word]
    if family:
        words = [word for word in words if word != family.lower()]
    return bool(words) and all(word in _GRADE_WORDS for word in words)


def readable(model_id: str) -> str:
    """A model's own name off its id: the part after the provider, without
    the cloud's prefix, date or revision, numbers joined by a point."""
    own = model_id.rsplit("/", 1)[-1].strip()
    low = _PUBLISHER_PREFIX.sub("", own.lower())
    low = _DATE_SUFFIX.sub("", _VERSION_SUFFIX.sub("", low))
    parts = [part for part in re.split(r"[-_ ]+", low) if part]
    words: list[str] = []
    for part in parts:
        if part.isdigit() and words and re.fullmatch(r"\d+(?:\.\d+)*", words[-1]) and "." not in words[-1]:
            words[-1] = f"{words[-1]}.{part}"
        elif part in _UPPER:
            words.append(part.upper())
        else:
            words.append(part[:1].upper() + part[1:])
    return " ".join(words) or model_id


def shown(entry) -> str:
    """What a person reads for `entry` (anything with `id`, `label` and,
    where it has them, `family` and `tier`): its label, or its own name
    where the label is empty, the raw id, or only a grade."""
    label = (getattr(entry, "label", None) or "").strip()
    model_id = getattr(entry, "id", "") or ""
    if not label or label == model_id or is_grade(label, getattr(entry, "family", None)):
        return readable(model_id)
    return label
