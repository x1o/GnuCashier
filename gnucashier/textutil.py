"""Name normalization shared by the report parsers and the book index.

Broker reports and hand-curated books spell the same instrument differently, and
both mix Latin and Cyrillic look-alikes freely, so any name matching has to fold
them first. Kept free of both the book side and the report side so either can
import it.
"""
from __future__ import annotations

import re

# Fold Latin homoglyphs to their Cyrillic look-alikes. Broker names and book
# names mix the two freely (e.g. 'БO-01' with a Latin O, '6P2' vs '6Р2'), which
# would otherwise defeat name matching and create duplicate commodities.
_HOMOGLYPH_FOLD = str.maketrans("ABCEHKMOPTXY", "АВСЕНКМОРТХУ")


def norm_name(s: str) -> str:
    """Uppercase, homoglyph-folded, stripped of everything but letters/digits."""
    return re.sub(r"[^0-9A-ZА-Я]", "", s.upper().translate(_HOMOGLYPH_FOLD))
