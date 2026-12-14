"""How much of a KG type's NAME the search text mentions.

A type's name is a short label for the concept ("Killing", "Commerce_buy"), so a
query that uses it is the strongest relevance signal there is, and neither arm
of hybrid search weighs it: the vector arm embeds the name inside a long
description, and the lexical arm's `ts_rank_cd` is small beside cosine scores,
so a long definition that mentions a word often outranks the type named for it.
Hybrid type search adds `NAME_WEIGHT * name_match(query, name)` to the score.

`name_match` is the fraction of the name's content-word stems that occur among
the query's stems (English Snowball, as PostgreSQL's `english` configuration):
"killing someone" vs "Killing" -> 1.0; vs "Suicide_attack" -> 0.0; "paying a
bill" vs "Commerce_pay" -> 0.5.
"""
from __future__ import annotations

import functools
import re
from typing import FrozenSet

NAME_WEIGHT = 0.15

_STOP = frozenset("""a an and are as at be by for from has have in is it its of on or
that the this to was were will with""".split())
_WORD = re.compile(r"[A-Za-z0-9]+")


@functools.lru_cache(maxsize=1)
def _stemmer():
    from nltk.stem.snowball import SnowballStemmer
    return SnowballStemmer("english")


def _words(text: str):
    # Split camelCase and snake_case: "CommercePay" / "Commerce_pay" -> commerce, pay
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text or "")
    return [w.lower() for w in _WORD.findall(spaced)]


@functools.lru_cache(maxsize=65536)
def stems(text: str) -> FrozenSet[str]:
    s = _stemmer()
    return frozenset(s.stem(w) for w in _words(text) if w not in _STOP)


def name_match(query: str, name: str) -> float:
    """Fraction of the name's stems found in the query, 0..1."""
    n = stems(name)
    if not n:
        return 0.0
    return len(n & stems(query)) / len(n)
