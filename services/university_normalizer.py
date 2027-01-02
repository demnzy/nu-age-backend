"""Canonical normalization and matching helpers for university/institution names.

All stored university names use the official full name without trailing
parenthesized acronyms (matching Hipolabs and the mobile/desktop app), e.g.:
    "Federal University of Technology, Minna"
instead of:
    "Federal University of Technology, Minna (FUTMINNA)"
"""

from __future__ import annotations

import re
from typing import Optional

UNIVERSITY_ACRONYM_MAP: dict[str, str] = {
    "unilag": "University of Lagos",
    "oau": "Obafemi Awolowo University",
    "ife": "Obafemi Awolowo University",
    "ui": "University of Ibadan",
    "cu": "Covenant University",
    "futa": "Federal University of Technology, Akure",
    "funaab": "Federal University of Agriculture, Abeokuta",
    "unn": "University of Nigeria, Nsukka",
    "abu": "Ahmadu Bello University",
    "abu zaria": "Ahmadu Bello University",
    "unilorin": "University of Ilorin",
    "lasu": "Lagos State University",
    "uniben": "University of Benin",
    "futminna": "Federal University of Technology, Minna",
    "fut minna": "Federal University of Technology, Minna",
    "futo": "Federal University of Technology, Owerri",
    "unizik": "Nnamdi Azikiwe University",
    "uniport": "University of Port Harcourt",
    "oou": "Olabisi Onabanjo University",
    "abuad": "Afe Babalola University",
    "pau": "Pan-Atlantic University",
    "buk": "Bayero University Kano",
    "unijos": "University of Jos",
    "unical": "University of Calabar",
    "uniuyo": "University of Uyo",
    "eksu": "Ekiti State University",
    "lautech": "Ladoke Akintola University of Technology",
    "kwasu": "Kwara State University",
    "unimaid": "University of Maiduguri",
    "delsu": "Delta State University",
    "esut": "Enugu State University of Science and Technology",
    "rsu": "Rivers State University",
    "rsust": "Rivers State University",
    "noun": "National Open University of Nigeria",
    "nda": "Nigerian Defence Academy",
    "aau": "Ambrose Alli University",
    "babcock": "Babcock University",
    "landmark": "Landmark University",
    "bowen": "Bowen University",
    "redeemers": "Redeemer's University",
    "redeemer's": "Redeemer's University",
    "nile": "Nile University of Nigeria",
}

_TRAILING_PAREN_RE = re.compile(r"\s*\([A-Za-z0-9 .,&'\-]{2,20}\)\s*$")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_WHITESPACE_RE = re.compile(r"\s+")
_PLACEHOLDERS = frozenset({"", "none", "null", "not specified", "n/a"})


def normalize_university_name(raw: Optional[str]) -> Optional[str]:
    """Normalize a raw university name to its canonical full name."""
    if raw is None:
        return None
    cleaned = _WHITESPACE_RE.sub(" ", str(raw)).strip()
    if cleaned.lower() in _PLACEHOLDERS:
        return None
    cleaned = cleaned.replace("\u2019", "'")
    cleaned = _TRAILING_PAREN_RE.sub("", cleaned).strip()
    if not cleaned or cleaned.lower() in _PLACEHOLDERS:
        return None
    mapped = UNIVERSITY_ACRONYM_MAP.get(cleaned.lower())
    if mapped:
        return mapped
    return cleaned


def university_match_key(raw: Optional[str]) -> str:
    """Return a punctuation-insensitive lowercase key for matching universities."""
    norm = normalize_university_name(raw)
    if not norm:
        return ""
    return _NON_ALNUM_RE.sub(" ", norm.lower()).strip()
