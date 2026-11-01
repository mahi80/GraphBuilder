"""Name normalisation used for entity resolution and lookups."""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

LEGAL_SUFFIXES = {
    "ltd", "limited", "pvt", "private", "inc", "incorporated", "corp", "corporation", "co", "company",
    "llp", "llc", "plc", "gmbh", "ag", "sa", "the",
}
HONORIFICS = {"mr", "mrs", "ms", "dr", "shri", "smt", "sri", "prof"}


def normalize_name(name: str) -> str:
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()
    s = s.lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    toks = [t for t in s.split() if t not in LEGAL_SUFFIXES and t not in HONORIFICS]
    return " ".join(toks) or s.strip()


def similarity(a: str, b: str) -> float:
    a, b = normalize_name(a), normalize_name(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ratio = SequenceMatcher(None, a, b).ratio()
    # acronym match: "State Bank of India" vs "SBI"
    def acro(x: str) -> str:
        return "".join(t[0] for t in x.split() if t not in {"of", "and", "for"})
    if (len(a) <= 6 and a.replace(" ", "") == acro(b)) or (len(b) <= 6 and b.replace(" ", "") == acro(a)):
        ratio = max(ratio, 0.95)
    return ratio
