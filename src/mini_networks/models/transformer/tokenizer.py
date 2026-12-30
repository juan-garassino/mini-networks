"""Tokenizers for TransformerLM: character-level and BPE."""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Optional


# One piece = a word with the space before it, a run of digits likewise, or any
# other single character. Every character lands in exactly one piece, so
# joining the pieces gives the text back.
_PIECE = re.compile(r" ?[^\W\d_]+| ?\d+|[\s\S]")


def _merge(ids: list[int], a: int, b: int, new: int) -> list[int]:
    """Replace every non-overlapping (a, b) in ids with new, left to right."""
    out: list[int] = []
    i = 0
    while i < len(ids):
        if i < len(ids) - 1 and ids[i] == a and ids[i + 1] == b:
            out.append(new)
            i += 2
        else:
            out.append(ids[i])
            i += 1
    return out


class BPETokenizer:
    """Byte-pair encoding over UTF-8 bytes, merged inside words only.

    Token ids 0..255 are raw bytes; each merge adds one id from 256 up. The
    text is first cut into pieces (see _PIECE) and a merge never joins two
    pieces, so a token is a piece of one word, optionally with the space in
    front of it (" de", " que", "ción") — never the end of one word glued to
    the start of the next.

    Small corpora want small vocabularies: a token is only learned if it is
    seen often enough. On 2M characters of Spanish, 1024 tokens leaves each
    one a few hundred uses; at 4096 most are used under 100 times.

    Special token: PAD = 0 (overlaps byte 0x00 — acceptable for text data).
    Tokenizers saved before 2026-12-14 merged across word boundaries; `load`
    keeps encoding those the way they were trained (word_bounded=False).
    """

    PAD = 0

    def __init__(self, word_bounded: bool = True):
        # merges: ordered list of (pair, merged_id)
        self.merges: list[tuple[tuple[int, int], int]] = []
        # vocab: id → bytes representation (for decode)
        self.vocab: dict[int, bytes] = {i: bytes([i]) for i in range(256)}
        self.word_bounded = word_bounded
        self._cache: dict[str, list[int]] = {}

    # ------------------------------------------------------------------
    # Training
    # ------------------------------------------------------------------

    def train(self, text: str, vocab_size: int = 512, min_frequency: int = 2) -> None:
        """Merge the most frequent adjacent pair until vocab_size is reached
        or no pair occurs min_frequency times.

        Works on the distinct pieces and their counts, and after each merge
        recounts only the pieces that contained the merged pair.
        """
        counts = Counter(_PIECE.findall(text))
        pieces = [list(piece.encode("utf-8")) for piece in counts]
        uses = list(counts.values())
        pairs: Counter = Counter()
        where: dict[tuple[int, int], set[int]] = defaultdict(set)
        for i, ids in enumerate(pieces):
            for pair in zip(ids, ids[1:]):
                pairs[pair] += uses[i]
                where[pair].add(i)

        for new_id in range(256 + len(self.merges), vocab_size):
            if not pairs:
                break
            # ties go to the larger pair, so the result does not depend on dict order
            best, freq = max(pairs.items(), key=lambda item: (item[1], item[0]))
            if freq < min_frequency:
                break
            for i in list(where[best]):
                ids = pieces[i]
                for pair in zip(ids, ids[1:]):
                    pairs[pair] -= uses[i]
                    where[pair].discard(i)
                ids = pieces[i] = _merge(ids, best[0], best[1], new_id)
                for pair in zip(ids, ids[1:]):
                    pairs[pair] += uses[i]
                    where[pair].add(i)
            del pairs[best]
            self.merges.append((best, new_id))
            self.vocab[new_id] = self.vocab[best[0]] + self.vocab[best[1]]
        self._cache.clear()

    # ------------------------------------------------------------------
    # Encode / decode
    # ------------------------------------------------------------------

    def encode(self, text: str) -> list[int]:
        """Encode text to ids: UTF-8 bytes, then apply the learned merges in training order."""
        if not self.word_bounded:
            return self._apply_merges(list(text.encode("utf-8")))
        out: list[int] = []
        for piece in _PIECE.findall(text):
            ids = self._cache.get(piece)
            if ids is None:
                ids = self._cache[piece] = self._apply_merges(list(piece.encode("utf-8")))
            out.extend(ids)
        return out

    def _apply_merges(self, ids: list[int]) -> list[int]:
        """Apply the merges in the order they were learned."""
        if len(ids) < 2:
            return ids
        present = set(zip(ids, ids[1:]))
        for (a, b), merged in self.merges:
            if (a, b) in present:
                ids = _merge(ids, a, b, merged)
                if len(ids) < 2:
                    break
                present = set(zip(ids, ids[1:]))
        return ids

    def decode(self, ids: list[int]) -> str:
        """Concatenate the byte strings of ``ids`` (skipping PAD = 0) and decode as UTF-8,
        replacing invalid sequences.
        """
        raw = b"".join(self.vocab.get(i, b"") for i in ids if i != self.PAD)
        return raw.decode("utf-8", errors="replace")

    @property
    def vocab_size(self) -> int:
        """256 byte ids plus one id per learned merge."""
        return 256 + len(self.merges)

    # ------------------------------------------------------------------
    # Save / load
    # ------------------------------------------------------------------

    def save(self, path: str) -> None:
        """Write the merge list as JSON ``{"merges": [[[a, b], id], ...]}``; the vocab is
        rebuilt from it on load.
        """
        data = {
            "merges": [[[a, b], merged_id] for (a, b), merged_id in self.merges],
            "word_bounded": self.word_bounded,
        }
        with open(path, "w") as f:
            json.dump(data, f)

    @classmethod
    def load(cls, path: str) -> "BPETokenizer":
        """Rebuild a tokenizer from a JSON file written by :meth:`save`."""
        with open(path) as f:
            data = json.load(f)
        tok = cls(word_bounded=data.get("word_bounded", False))
        for (pair, merged_id) in data["merges"]:
            a, b = pair
            tok.merges.append(((a, b), merged_id))
            tok.vocab[merged_id] = tok.vocab[a] + tok.vocab[b]
        return tok


class ByteTokenizer:
    """UTF-8 bytes as ids (vocab 256): no learned vocabulary, for H-Net-style models that learn their own chunks."""

    vocab_size = 256

    def encode(self, text: str) -> list[int]:
        return list(text.encode("utf-8"))

    def decode(self, ids: list[int]) -> str:
        return bytes(i for i in ids if 0 <= i < 256).decode("utf-8", errors="replace")

    def save(self, path: str) -> None:
        with open(path, "w") as f:
            json.dump({"type": "byte"}, f)


class CharTokenizer:
    """Character-level tokenizer: one id per distinct character.

    ``from_text`` reserves id 0 for PAD and numbers characters from 1. When
    built from ``TextFileDataset``'s vocabulary (ids from 0), id 0 is a real
    character, so ``encode`` cannot tell it from an unknown char; ``decode``
    keeps it (only a character literally named ``<PAD>`` is dropped).
    """
    PAD = 0

    def __init__(self, vocab: Optional[dict[str, int]] = None):
        self.stoi: dict[str, int] = vocab or {}
        self.itos: dict[int, str] = {v: k for k, v in self.stoi.items()} if vocab else {}

    @classmethod
    def from_text(cls, text: str) -> "CharTokenizer":
        """Build a vocabulary from the sorted set of characters in ``text`` (ids 1..N, 0 = PAD)."""
        chars = sorted(set(text))
        stoi = {c: i + 1 for i, c in enumerate(chars)}  # 0 reserved for PAD
        tok = cls(stoi)
        tok.itos = {v: k for k, v in stoi.items()}
        tok.itos[0] = "<PAD>"
        return tok

    @property
    def vocab_size(self) -> int:
        """Number of characters plus one for PAD."""
        return len(self.stoi) + 1  # +1 for PAD

    def encode(self, text: str) -> list[int]:
        """Map each character to its id; unknown characters become PAD (0)."""
        return [self.stoi.get(c, self.PAD) for c in text]

    def decode(self, ids: list[int]) -> str:
        """Join the characters for ``ids``, skipping padding and unknown ids."""
        # id 0 is padding only when no character owns it: a vocabulary built by
        # TextFileDataset numbers its characters from 0 (usually the line break)
        return "".join(self.itos[i] for i in ids if i in self.itos and self.itos[i] != "<PAD>")

    def save(self, path: str) -> None:
        """Write the char -> id mapping (``stoi``) as JSON."""
        with open(path, "w") as f:
            json.dump(self.stoi, f)

    @classmethod
    def load(cls, path: str) -> "CharTokenizer":
        """Rebuild a tokenizer from a JSON ``stoi`` file written by :meth:`save`."""
        with open(path) as f:
            stoi = json.load(f)
        return cls(stoi)
