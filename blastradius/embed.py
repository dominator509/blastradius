"""Dependency-free text embedder: hashed lowercase words and character trigrams, unit length.

It measures shared words and word pieces, not meaning. It exists so hybrid
(vector + full-text) retrieval runs with no model, no network and no key.
Swap `embed()` for a real model and nothing else changes.
"""
import hashlib
import math
import re

DIM = 384


def embed(text: str):
    text = (text or "").lower()
    words = re.findall(r"[a-z0-9]+", text)
    grams = []
    for w in words:
        padded = f"^{w}$"
        grams += [padded[i:i + 3] for i in range(len(padded) - 2)]
    vec = [0.0] * DIM
    for tok, wt in [(w, 2.0) for w in words] + [(g, 1.0) for g in grams]:
        h = int.from_bytes(hashlib.blake2b(tok.encode(), digest_size=8).digest(), "big")
        vec[h % DIM] += wt if (h >> 63) & 1 else -wt
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]
