"""Semantic memory search (V2.5): local embeddings through Ollama + keyword search, fused.

* Index: memories (all domains), the skill library and the task history, embedded with a local Ollama embedding
  model (default nomic-embed-text, ~270 MB, runs on the GPU next to the chat model). Vectors live in SQLite and are
  re-embedded only when an item's text changes.
* Search: keyword (FTS5 bm25) and vector (cosine) results are merged by reciprocal-rank fusion. Every hit carries
  its domain and source attribution.
* Without the embedding model (Ollama off, model not pulled, or memory.semantic = false) search falls back to
  keyword only and says so: `search()` returns the mode used.
* Memories that contain credentials are never embedded (and can't be stored in the first place: see store.py).
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import numpy as np

from jarvis.memory.domains import DOMAINS, normalise
from jarvis.security.secrets import find_secret, redact_secrets

if TYPE_CHECKING:
    from jarvis.core.services import Services

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS embeddings (
    item_type TEXT NOT NULL,      -- memory | skill | task | report
    item_id TEXT NOT NULL,
    model TEXT NOT NULL,
    hash TEXT NOT NULL,
    dim INTEGER NOT NULL,
    vec BLOB NOT NULL,
    updated REAL NOT NULL,
    PRIMARY KEY (item_type, item_id, model)
);
"""

# Calibrated on nomic-embed-text: related pairs score ~0.5-0.7, unrelated ~0.3-0.45.
MIN_COSINE = 0.45         # a semantic-only hit must reach this ...
SEM_SPREAD = 0.08         # ... and be within this of the best match
SEM_FLOOR, SEM_TOP = 0.42, 0.72   # cosine range mapped to a 0..1 semantic score
BATCH = 32
TASK_HISTORY_LIMIT = 500


def _words(text: str) -> list[str]:
    return [w for w in "".join(c.lower() if c.isalnum() else " " for c in text or "").split() if len(w) > 1]


def _stem(w: str) -> str:
    """Crude stemming so 'hosted'/'hosting'/'host' and 'goals'/'goal' meet."""
    for suf in ("ing", "ed", "es", "s"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[: -len(suf)]
    return w


class EmbedError(RuntimeError):
    pass


class Embedder:
    """Embeddings from the local Ollama server."""

    def __init__(self, settings):
        self.settings = settings
        self._ok: tuple[float, bool] = (0.0, False)

    @property
    def model(self) -> str:
        return self.settings.get("memory.embed_model", "nomic-embed-text")

    @property
    def host(self) -> str:
        return self.settings.get("llm.ollama_host", "http://127.0.0.1:11434").rstrip("/")

    def available(self) -> bool:
        if not self.settings.get("memory.semantic", True):
            return False
        checked, ok = self._ok
        if time.time() - checked < 60:
            return ok
        import httpx

        try:
            names = [m["name"] for m in httpx.get(f"{self.host}/api/tags", timeout=3).json().get("models", [])]
            ok = any(n == self.model or n.split(":")[0] == self.model.split(":")[0] for n in names)
        except Exception:
            ok = False
        self._ok = (time.time(), ok)
        return ok

    def embed(self, texts: list[str], query: bool = False, timeout: float = 120) -> np.ndarray:
        import httpx

        if "nomic" in self.model:   # nomic-embed-text is trained with task prefixes
            texts = [("search_query: " if query else "search_document: ") + t for t in texts]
        try:
            r = httpx.post(f"{self.host}/api/embed", json={"model": self.model, "input": texts, "keep_alive": "24h"},
                           timeout=timeout)
            r.raise_for_status()
            vecs = np.asarray(r.json()["embeddings"], dtype=np.float32)
        except Exception as e:
            if not isinstance(e, httpx.TimeoutException):   # a slow (cold) model is not a missing model
                self._ok = (time.time(), False)
            raise EmbedError(f"embedding failed: {type(e).__name__}: {e}") from e
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        return vecs / np.maximum(norms, 1e-9)


@dataclass
class Hit:
    type: str                 # memory | skill | task | report
    id: str
    domain: str
    text: str
    source: str = ""          # who/what created it: user, agent:<name>, learned, learning engine, task
    source_ref: str = ""      # where the information came from: URL, file, task id ...
    approved: bool = True
    kind: str = ""
    updated: float = 0.0
    score: float = 0.0
    how: list[str] = field(default_factory=list)   # "keyword", "semantic 0.71"
    similarity: float = 0.0                         # cosine to the query (0 when semantic search was off)

    def line(self) -> str:
        src = self.source_ref or self.source
        flag = "" if self.approved else " [pending approval]"
        return (f"[{DOMAINS.get(self.domain, self.domain)}]{flag} {self.text[:400]}"
                + (f"  (source: {src}; id {self.id})" if src else f"  (id {self.id})"))


class MemoryIndex:
    def __init__(self, services: "Services"):
        self.s = services
        self.store = services.store
        self.store.execute(SCHEMA)
        self.embedder = Embedder(services.settings)
        self._lock = threading.Lock()
        self._matrix: tuple[str, list[tuple[str, str]], np.ndarray] | None = None   # (model, keys, vectors)

    # -- items ----------------------------------------------------------------------------------
    def _items(self) -> dict[tuple[str, str], dict[str, Any]]:
        items: dict[tuple[str, str], dict[str, Any]] = {}
        for r in self.store.query("SELECT * FROM memories"):
            items[("memory", r["id"])] = {
                "text": r["content"] + (f" ({r['tags']})" if r["tags"] else ""), "domain": r["domain"],
                "source": r["source"], "source_ref": r.get("source_ref", ""), "approved": bool(r["approved"]),
                "kind": r["kind"], "updated": r["updated"], "display": r["content"],
                "secret": bool(find_secret(r["content"]))}   # stored by an old version: never returned
        try:
            from jarvis.learning.library import SkillLibrary

            for sk in SkillLibrary(self.store).list():
                refs = ", ".join(x.get("ref", "") for x in sk["sources"][:3])
                items[("skill", sk["id"])] = {
                    "text": f"{sk['name'].replace('_', ' ')}: {sk['description']}. {sk['instructions'][:1500]}",
                    "display": f"skill {sk['name']} v{sk['current_version']} ({sk['effective_stage']}): {sk['description']}",
                    "domain": "skills", "source": "learning engine", "source_ref": refs, "approved": True,
                    "kind": sk["kind"], "updated": sk["updated"]}
        except Exception as e:   # the skill tables may not exist in very old databases
            log.debug("skills not indexed: %s", e)
        for r in self.store.query("SELECT id, title, status, data, updated FROM tasks "
                                  "WHERE status IN ('completed','unverified','failed') ORDER BY updated DESC LIMIT ?",
                                  (TASK_HISTORY_LIMIT,)):
            try:
                d = json.loads(r["data"])
            except ValueError:
                d = {}
            result = redact_secrets(str(d.get("result") or d.get("error") or ""))[:600]
            when = time.strftime("%Y-%m-%d", time.localtime(r["updated"]))
            items[("task", r["id"])] = {
                "text": f"{r['title']}. {result}", "display": f"{when} task '{r['title']}' {r['status']}: {result[:300]}",
                "domain": "task_history", "source": f"task ({d.get('agent', '')})", "source_ref": f"task {r['id']}",
                "approved": True, "kind": r["status"], "updated": r["updated"]}
        try:
            reports = self.store.query("SELECT id, question, summary, domain, status, updated FROM research_reports "
                                       "WHERE status IN ('done','partial')")
        except Exception:   # table is created by the research engine on first use
            reports = []
        for r in reports:
            when = time.strftime("%Y-%m-%d", time.localtime(r["updated"]))
            items[("report", r["id"])] = {
                "text": f"{r['question']}. {r['summary'][:1500]}",
                "display": f"{when} research report '{r['question']}': {r['summary'][:300]}",
                "domain": r["domain"], "source": "research engine", "source_ref": f"report {r['id']}",
                "approved": True, "kind": r["status"], "updated": r["updated"]}
        return items

    @staticmethod
    def _hash(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]

    # -- indexing -------------------------------------------------------------------------------
    def sync(self, max_items: int = 2000, timeout: float = 120) -> int:
        """Embed new or changed items, drop vectors of deleted ones. Returns how many were embedded."""
        if not self.embedder.available():
            return 0
        model = self.embedder.model
        with self._lock:
            items = self._items()
            have = {(r["item_type"], r["item_id"]): r["hash"] for r in self.store.query(
                "SELECT item_type, item_id, hash FROM embeddings WHERE model=?", (model,))}
            for key in set(have) - set(items):
                self.store.execute("DELETE FROM embeddings WHERE item_type=? AND item_id=? AND model=?",
                                   (key[0], key[1], model))
            todo = [(k, v["text"]) for k, v in items.items()
                    if have.get(k) != self._hash(v["text"]) and not v.get("secret")]
            todo = todo[:max_items]
            done = 0
            for i in range(0, len(todo), BATCH):
                part = todo[i:i + BATCH]
                vecs = self.embedder.embed([t[:4000] for _, t in part], timeout=timeout)
                now = time.time()
                for ((typ, iid), text), vec in zip(part, vecs):
                    self.store.execute(
                        "INSERT OR REPLACE INTO embeddings(item_type, item_id, model, hash, dim, vec, updated) "
                        "VALUES (?,?,?,?,?,?,?)", (typ, iid, model, self._hash(text), len(vec), vec.tobytes(), now))
                done += len(part)
            if done or set(have) - set(items):
                self._matrix = None
            return done

    def sync_in_background(self) -> None:
        def run():
            try:
                n = self.sync()
                if n:
                    log.info("semantic index: embedded %d item(s)", n)
            except Exception as e:
                log.info("semantic index sync skipped: %s", e)

        threading.Thread(target=run, name="memory-index", daemon=True).start()

    def _vectors(self) -> tuple[list[tuple[str, str]], np.ndarray]:
        model = self.embedder.model
        if self._matrix is None or self._matrix[0] != model:
            rows = self.store.query("SELECT item_type, item_id, vec FROM embeddings WHERE model=?", (model,))
            keys = [(r["item_type"], r["item_id"]) for r in rows]
            mat = (np.vstack([np.frombuffer(r["vec"], dtype=np.float32) for r in rows]) if rows
                   else np.zeros((0, 1), dtype=np.float32))
            self._matrix = (model, keys, mat)
        return self._matrix[1], self._matrix[2]

    def status(self) -> dict[str, Any]:
        model = self.embedder.model
        n = self.store.query("SELECT COUNT(*) AS n FROM embeddings WHERE model=?", (model,))[0]["n"]
        return {"semantic": self.embedder.available(), "model": model, "indexed": n}

    # -- search ---------------------------------------------------------------------------------
    def search(self, query: str, domains: list[str] | None = None, approved_only: bool = True, limit: int = 8,
               include: tuple[str, ...] = ("memory", "skill", "task", "report"),
               timeout: float = 30) -> tuple[list[Hit], str]:
        """Hybrid search. Returns (hits, mode) where mode says honestly which search was used."""
        query = (query or "").strip()
        if not query:
            return [], "empty query"
        doms = [d for d in (normalise(x) for x in (domains or [])) if d]
        items = self._items()

        def allowed(key: tuple[str, str]) -> bool:
            it = items.get(key)
            if it is None or key[0] not in include or it.get("secret"):
                return False
            if doms and it["domain"] not in doms:
                return False
            return it["approved"] or not approved_only

        # keyword candidates, best first
        from jarvis.memory.store import STOPWORDS

        kw = [("memory", r["id"]) for r in self.store.search_memories(query, approved_only, 40, doms or None)]
        try:
            from jarvis.learning.library import SkillLibrary

            kw += [("skill", s["id"]) for s in SkillLibrary(self.store).search(query, 10, usable_only=False)]
        except Exception:
            pass
        words = [w.lower().strip("?.,!") for w in query.split() if len(w) > 3 and w.lower() not in STOPWORDS][:6]
        if words:
            for kind in ("task", "report"):
                kw += [k for k, v in items.items() if k[0] == kind and any(w in v["text"].lower() for w in words)][:20]
        kw = [k for k in dict.fromkeys(kw) if allowed(k)]
        qterms = {_stem(w) for w in _words(query) if w not in STOPWORDS} or {_stem(w) for w in _words(query)}

        def overlap(k) -> float:   # share of the query's words the item contains: one common word is weak evidence
            have = {_stem(w) for w in _words(items[k]["text"])}
            return len(qterms & have) / max(1, len(qterms))

        kw_score = {k: overlap(k) / (1 + 0.25 * i) for i, k in enumerate(kw)}
        kw_score = {k: v for k, v in kw_score.items() if v > 0}

        # semantic similarity of every indexed item
        cos: dict[tuple[str, str], float] = {}
        mode = "keyword only"
        if self.embedder.available():
            try:
                # newly added items become searchable right away (only a few when the caller is in a hurry)
                self.sync(max_items=64 if timeout >= 10 else 8, timeout=timeout)
                keys, mat = self._vectors()
                if len(keys):
                    q = self.embedder.embed([query], query=True, timeout=timeout)[0]
                    sims = mat @ q
                    cos = {k: float(v) for k, v in zip(keys, sims) if allowed(k)}
                mode = f"semantic + keyword ({self.embedder.model})"
            except EmbedError as e:
                mode = f"keyword only (embedding model unavailable: {str(e)[:80]})"
        elif self.s.settings.get("memory.semantic", True):
            mode = f"keyword only (embedding model '{self.embedder.model}' not installed or Ollama not running)"

        # fuse: semantic hits must be near the best match; keyword hits keep a smaller weight
        best = max(cos.values(), default=0.0)
        cutoff = max(MIN_COSINE, best - SEM_SPREAD)
        candidates = set(kw_score) | {k for k, c in cos.items() if c >= cutoff}
        scored = []
        for k in candidates:
            how = []
            sem = 0.0
            if k in cos:
                sem = min(1.0, max(0.0, (cos[k] - SEM_FLOOR) / (SEM_TOP - SEM_FLOOR)))
                if cos[k] >= cutoff:
                    how.append(f"semantic {cos[k]:.2f}")
            if k in kw_score:
                how.append("keyword")
            score = (0.65 * sem + 0.35 * kw_score.get(k, 0.0)) if cos else kw_score.get(k, 0.0)
            if how:
                scored.append((score, k, how))
        hits = []
        for score, k, how in sorted(scored, key=lambda x: -x[0])[:limit]:
            it = items[k]
            hits.append(Hit(k[0], k[1], it["domain"], it["display"], it["source"], it["source_ref"], it["approved"],
                            it["kind"], it["updated"], round(score, 3), how, round(cos.get(k, 0.0), 3)))
        return hits, mode


def get_index(services: "Services") -> MemoryIndex:
    idx = services.extras.get("memory_index")
    if idx is None:
        idx = services.extras["memory_index"] = MemoryIndex(services)
    return idx
