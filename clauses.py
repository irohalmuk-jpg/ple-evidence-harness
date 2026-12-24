"""Local code-clause lookup over the task's own documents.

At first use the harness indexes the text-like documents inside the
task container (standards excerpts, briefs, data sheets) into chunks
keyed by clause/section headings. The ``lookup_clause`` tool then
answers from that index -- BM25-flavoured token scoring with an exact
clause-number bonus -- so the worker cites the clause that is actually
in the task files instead of reconstructing a code from model memory.
Every hit carries its document name and clause id, ready to paste
into the evidence ledger as source + locator.
"""

from __future__ import annotations

import math
import re
import shlex
from collections import Counter

_HEADING = re.compile(
    r"^\s{0,3}(?:#{1,6}\s*)?"
    r"(?:(?:clause|section|article|chapter|part|table|figure|fig\.?|appendix|annex)\s+)?"
    r"([A-Z]?\d+(?:\.\d+){0,4})\b[.)\s:-]+(.{0,120})$",
    re.IGNORECASE)
_MD_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.{1,120})$")
_TOKEN = re.compile(r"[a-z0-9]+(?:\.\d+)*")
_STOP = frozenset(
    "the a an of to in for and or is are be shall should with by at on "
    "from as it this that when where which".split())
_TEXT_EXTS = ("txt", "md", "csv", "json", "yaml", "yml", "xml", "html",
              "rst", "tex", "py")
MAX_FILES = 80
MAX_DOC_CHARS = 400_000
MAX_CHUNK_CHARS = 2_400


def _tokens(text: str) -> list[str]:
    return [t for t in _TOKEN.findall(text.lower()) if t not in _STOP]


class ClauseIndex:
    def __init__(self) -> None:
        self.chunks: list[dict] = []  # {doc, clause, heading, text, tf}
        self.documents: list[str] = []
        self._df: Counter = Counter()

    # -- indexing -------------------------------------------------------
    def add_document(self, name: str, text: str) -> int:
        """Index one document; returns the number of chunks added."""
        text = (text or "")[:MAX_DOC_CHARS]
        if not text.strip():
            return 0
        self.documents.append(name)
        chunks: list[dict] = []
        clause, heading, buffer = "", "", []

        def flush() -> None:
            body = "\n".join(buffer).strip()
            if body:
                chunks.append({"doc": name, "clause": clause,
                               "heading": heading, "text": body})

        for line in text.splitlines():
            match = _HEADING.match(line)
            md = None if match else _MD_HEADING.match(line)
            if match and len(line) < 160:
                flush()
                clause, heading, buffer = match.group(1), line.strip(), [line]
            elif md:
                flush()
                clause, heading, buffer = "", md.group(1).strip(), [line]
            else:
                buffer.append(line)
                if sum(len(x) for x in buffer) > MAX_CHUNK_CHARS and not clause:
                    flush()
                    buffer = []
        flush()
        # Split oversized clause chunks so snippets stay readable.
        final: list[dict] = []
        for chunk in chunks:
            body = chunk["text"]
            while len(body) > MAX_CHUNK_CHARS:
                cut = body.rfind("\n", 0, MAX_CHUNK_CHARS)
                cut = cut if cut > 400 else MAX_CHUNK_CHARS
                final.append({**chunk, "text": body[:cut]})
                body = body[cut:].lstrip("\n")
            if body.strip():
                final.append({**chunk, "text": body})
        for chunk in final:
            chunk["tf"] = Counter(_tokens(chunk["text"]))
            for token in chunk["tf"]:
                self._df[token] += 1
            self.chunks.append(chunk)
        return len(final)

    @classmethod
    def from_texts(cls, documents: dict[str, str]) -> "ClauseIndex":
        index = cls()
        for name, text in documents.items():
            index.add_document(name, text)
        return index

    # -- search -----------------------------------------------------------
    def search(self, query: str, k: int = 5) -> list[dict]:
        """Top-``k`` chunks for ``query`` with doc/clause/snippet/score."""
        query_tokens = _tokens(query)
        if not query_tokens or not self.chunks:
            return []
        clause_numbers = [t for t in query_tokens if re.fullmatch(r"[a-z]?\d+(\.\d+)+", t)]
        total = len(self.chunks)
        scored: list[tuple[float, dict]] = []
        for chunk in self.chunks:
            score = 0.0
            for token in set(query_tokens):
                tf = chunk["tf"].get(token, 0)
                if tf:
                    idf = math.log(1.0 + total / (1 + self._df[token]))
                    score += (1.0 + math.log(tf)) * idf
            if chunk["clause"] and chunk["clause"].lower() in clause_numbers:
                score += 10.0  # an exact clause-number ask wins outright
            if score > 0:
                scored.append((score, chunk))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        results = []
        for score, chunk in scored[:k]:
            snippet = " ".join(chunk["text"].split())[:600]
            results.append({"doc": chunk["doc"], "clause": chunk["clause"],
                            "heading": chunk["heading"], "snippet": snippet,
                            "score": round(score, 3)})
        return results

    def render(self, query: str, k: int = 5) -> str:
        hits = self.search(query, k)
        if not hits:
            return (f"no clause in the task documents matches {query!r} "
                    f"({len(self.documents)} documents, "
                    f"{len(self.chunks)} chunks indexed)")
        lines = []
        for hit in hits:
            where = hit["doc"] + (f" clause {hit['clause']}" if hit["clause"] else "")
            lines.append(f"[{where}] {hit['snippet']}")
        return "\n\n".join(lines)

    # -- building from the task container --------------------------------
    async def build_from_session(self, session, workdir: str) -> str:
        """Index text-like files under ``workdir`` via the session.

        Returns a one-line summary for the log. Failures are reported,
        never raised: clause lookup is an aid, not a hard dependency.
        """
        names = " -o ".join(f"-iname '*.{ext}'" for ext in _TEXT_EXTS)
        command = (f"find {shlex.quote(workdir)} -type f \\( {names} \\) "
                   f"-size -2M 2>/dev/null | head -n {MAX_FILES}")
        try:
            result = await session.exec(command, timeout_sec=60)
        except Exception as exc:  # bridge.TaskError / Cancelled handled by caller types
            return f"clause index: file listing failed ({exc})"
        paths = [p.strip() for p in result.get("output", "").splitlines() if p.strip()]
        indexed = 0
        for path in paths:
            try:
                raw = await session.read_file(path)
            except Exception:
                continue
            if b"\x00" in raw[:4096]:
                continue  # binary despite the extension
            indexed += self.add_document(path, raw.decode("utf-8", "replace"))
        return (f"clause index: {len(self.documents)} documents, "
                f"{indexed} chunks from {len(paths)} candidate files")
