"""Text embedders for the semantic cache.

``LocalConceptEmbedder`` (default) runs fully offline with no model download:

1. lower-case the text and map known phrases to shared *concept* tokens, so
   paraphrases converge ("money back" -> refund, "two-factor authentication"
   -> 2fa, "what are the steps to" / "how do I" -> howto intent);
2. split into words, drop stop words, apply light stemming (plans -> plan);
3. drop "exact tokens" (anything containing a digit: numbers, IDs, versions).
   Those are matched exactly by the cache instead, because "order 1234" and
   "order 1235" are different questions however similar the words look;
4. hash each remaining token into a fixed 1024-dim vector (intent tokens
   weigh 0.5, content tokens 1.0) and L2-normalize, so cosine similarity
   measures overlap of concepts.

It is a documented substitute for neural embeddings: strong on rephrasings
that share vocabulary or a mapped concept, weak on paraphrases with no shared
words at all. ``RemoteEmbedder`` plugs in any OpenAI-compatible
``/embeddings`` API for true semantic similarity; switching is one env var
(PRISM_EMBEDDER=remote). Entries record which embedder produced them and are
only ever compared with vectors from the same embedder.
"""

from __future__ import annotations

import re
import zlib
from typing import Protocol

import numpy as np

from prism.providers.http import httpx


class Embedder(Protocol):
    id: str

    async def embed(self, text: str) -> np.ndarray:
        """Return an L2-normalized float32 vector (all zeros if there is nothing to embed)."""
        ...


_TOKEN = re.compile(r"[a-z0-9]+(?:[-'][a-z0-9]+)*")
_HAS_DIGIT = re.compile(r"\d")


def exact_tokens(text: str) -> list[str]:
    """Tokens that must match exactly for a cache hit (numbers, IDs, salts)."""
    return sorted({t for t in _TOKEN.findall(text.lower()) if _HAS_DIGIT.search(t)})


# Phrase -> concept. Longest phrases are applied first so "what are the steps to"
# wins over "what are". Kept deliberately small and generic.
CONCEPTS: dict[str, tuple[str, ...]] = {
    "intent_howto": ("what are the steps to", "what is the process to", "how do i", "how can i", "how would i",
                     "how to", "steps to", "way to", "walk me through"),
    "intent_what": ("what is", "what's", "what are", "define", "meaning of"),
    "intent_can": ("is it possible to", "am i able to", "can i", "could i"),
    "intent_why": ("why",),
    "concept_twofactor": ("two-factor authentication", "two factor authentication", "multi-factor authentication",
                    "two-factor", "2fa", "mfa", "authenticator app"),
    "concept_password": ("password", "passcode", "passphrase"),
    "concept_login": ("sign in", "log in", "login", "signin", "logon"),
    "concept_signup": ("sign up", "create an account", "register"),
    "concept_refund": ("money back", "reimbursement", "reimburse", "refund"),
    "concept_purchase": ("paid for", "purchased", "purchase", "bought", "buy"),
    "concept_cancel": ("cancellation", "cancel", "unsubscribe"),
    "concept_delete": ("delete", "remove", "erase"),
}
_PHRASES = sorted(((p, c) for c, ps in CONCEPTS.items() for p in ps), key=lambda pc: -len(pc[0]))
_PHRASE_RX = re.compile(r"\b(" + "|".join(re.escape(p) for p, _ in _PHRASES) + r")\b")
_PHRASE_TO_CONCEPT = dict(_PHRASES)

STOP_WORDS = frozenset(
    [
        "a", "an", "the", "my", "our", "your", "their", "his", "her", "its", "me", "i", "we", "you", "they", "it",
        "this", "that", "these", "those", "of", "on", "in", "at", "to", "for", "from", "by", "with", "about", "into",
        "over", "under", "and", "or", "but", "if", "then", "so", "do", "does", "did", "is", "are", "was", "were",
        "be", "been", "being", "have", "has", "had", "will", "would", "should", "could", "can", "may", "might",
        "must", "shall", "please", "get", "got", "just", "also", "any", "some", "there", "here",
    ]
)


def _stem(token: str) -> str:
    for suffix in ("ing", "ies", "es", "s", "ed"):
        if token.endswith(suffix) and len(token) - len(suffix) >= 3:
            return token[: -len(suffix)] + ("y" if suffix == "ies" else "")
    return token


INTENT_WEIGHT = 0.5


class LocalConceptEmbedder:
    id = "local-concept-v1"

    def __init__(self, dimensions: int = 1024):
        self._dims = dimensions

    def tokens(self, text: str) -> list[str]:
        lowered = _PHRASE_RX.sub(lambda m: f" {_PHRASE_TO_CONCEPT[m.group(1)]} ", text.lower())
        out = []
        # Concept names contain "_" (not a token character), so drop it to keep
        # "intent_howto" as a single token "intenthowto".
        for token in _TOKEN.findall(lowered.replace("_", "")):
            if token in STOP_WORDS or _HAS_DIGIT.search(token):
                continue
            out.append(token if token.startswith(("intent", "concept")) else _stem(token))
        return sorted(set(out))

    async def embed(self, text: str) -> np.ndarray:
        return self.embed_sync(text)

    def embed_sync(self, text: str) -> np.ndarray:
        vector = np.zeros(self._dims, dtype=np.float32)
        for token in self.tokens(text):
            # Question-framing intents ("how do I", "what is") are shared by many
            # unrelated prompts, so they count half as much as content words.
            weight = INTENT_WEIGHT if token.startswith("intent") else 1.0
            vector[zlib.crc32(token.encode()) % self._dims] += weight
        norm = np.linalg.norm(vector)
        return vector / norm if norm else vector


class RemoteEmbedder:
    """Any OpenAI-compatible embeddings endpoint (OpenAI, OpenRouter, Ollama, ...)."""

    def __init__(self, client: httpx.AsyncClient, base_url: str, api_key: str, model: str, timeout_s: float = 10.0):
        self.id = f"remote:{model}"
        self._client = client
        self._url = f"{base_url.rstrip('/')}/embeddings"
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._model = model
        self._timeout = timeout_s

    async def embed(self, text: str) -> np.ndarray:
        response = await self._client.post(
            self._url, json={"model": self._model, "input": text}, headers=self._headers, timeout=self._timeout
        )
        response.raise_for_status()
        vector = np.asarray(response.json()["data"][0]["embedding"], dtype=np.float32)
        norm = np.linalg.norm(vector)
        return vector / norm if norm else vector
