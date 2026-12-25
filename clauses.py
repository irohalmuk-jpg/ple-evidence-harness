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

import json
import math
import posixpath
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
              "rst", "tex", "py", "ifc")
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
        """Index one document; returns the number of chunks added.

        JSON briefs (e.g. ``agent_view.json``) are parsed, not indexed
        raw: long string values -- the binding brief text -- become
        their own documents keyed by JSON pointer, and scalar leaves
        become ``pointer = value`` lines, so a lookup can cite
        ``agent_view.json#/brief_document`` clause 4.2 or
        ``#/program/0/sound_power_db``. Phase 3 indexed 0 documents
        for exactly such a task and the lookup never fired.
        """
        text = (text or "")[:MAX_DOC_CHARS]
        if not text.strip():
            return 0
        if name.lower().endswith(".json") or text.lstrip()[:1] in "{[":
            try:
                data = json.loads(text)
            except ValueError:
                data = None
            if isinstance(data, (dict, list)):
                self.documents.append(name)
                return self._add_json(name, data)
        self.documents.append(name)
        return self._add_text(name, text)

    def _add_json(self, name: str, data) -> int:
        chunks = 0
        scalars: list[str] = []

        def walk(node, pointer: str) -> None:
            nonlocal chunks
            if isinstance(node, dict):
                for key, value in node.items():
                    walk(value, f"{pointer}/{key}")
            elif isinstance(node, list):
                for i, value in enumerate(node):
                    walk(value, f"{pointer}/{i}")
            elif isinstance(node, str) and len(node) >= 200:
                # Binding brief/spec text embedded in JSON: index it
                # like a document so clause headings inside it work.
                chunks += self._add_text(f"{name}#{pointer}", node)
            elif node is not None:
                label = pointer.strip("/").replace("/", " ").replace(
                    "_", " ")
                scalars.append(f"{pointer} ({label}) = {node!r}")

        walk(data, "")
        # Batch scalar leaves; each line carries its JSON pointer as
        # the citable locator.
        batch: list[str] = []
        size = 0
        for line in scalars:
            if size + len(line) > MAX_CHUNK_CHARS and batch:
                chunks += self._add_text(name, "\n".join(batch))
                batch, size = [], 0
            batch.append(line)
            size += len(line) + 1
        if batch:
            chunks += self._add_text(name, "\n".join(batch))
        return chunks

    def _add_text(self, name: str, text: str) -> int:
        text = (text or "")[:MAX_DOC_CHARS]
        if not text.strip():
            return 0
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
            snippet = " ".join(chunk["text"].split())[:400]
            results.append({"doc": chunk["doc"], "clause": chunk["clause"],
                            "heading": chunk["heading"], "snippet": snippet,
                            "score": round(score, 3)})
        return results

    def render(self, query: str, k: int = 3) -> str:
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

    def brief_summary(self, max_chars: int = 4000) -> str:
        """Whole-brief index for planner/worker prompts.

        Artifacts run 51715786525 ended with "The brief was
        truncated" because tool results are clipped and the worker
        kept re-dumping the brief. The index is built deterministically
        before planning; this summary (documents + every clause /
        heading id) proves the full brief is indexed and tells the
        model to pull exact text via lookup_clause instead of
        re-reading whole files.
        """
        if not self.documents:
            return "brief index: no task documents indexed"
        lines = [f"brief index: {len(self.documents)} documents, "
                 f"{len(self.chunks)} chunks; full text is fully indexed -- "
                 "use lookup_clause for exact clauses, do not dump "
                 "whole brief files"]
        docs = list(self.documents)
        for chunk in self.chunks:  # JSON-embedded briefs: name#pointer
            if chunk["doc"] not in docs:
                docs.append(chunk["doc"])
        for doc in docs:
            ids = []
            for chunk in self.chunks:
                label = chunk["clause"] or chunk["heading"]
                if chunk["doc"] == doc and label and label not in ids:
                    ids.append(label)
            lines.append(f"- {doc}: " + (", ".join(ids[:60])
                                         if ids else "(no headings)"))
        text = "\n".join(lines)
        return text[:max_chars]

    # -- building from the task container --------------------------------
    async def build_from_session(self, session, workdir: str) -> str:
        """Index text-like files under ``workdir`` via the session.

        Returns a one-line summary for the log. Failures are reported,
        never raised: clause lookup is an aid, not a hard dependency.
        """
        names = " -o ".join(f"-iname '*.{ext}'" for ext in _TEXT_EXTS)
        # List RELATIVE paths and re-join with workdir for read_file.
        # Absolute paths echoed back by exec are not guaranteed to be
        # readable through read_file (path-translating sessions rewrite
        # them); phase 3 listed 4 candidates and indexed 0 documents
        # that way. Our own checkpoint dir is excluded so the index
        # never cites itself.
        command = (f"cd {shlex.quote(workdir)} && find . -type f "
                   f"-not -path './{'.ple-harness'}/*' \\( {names} \\) "
                   f"-size -2M 2>/dev/null | sort | head -n {MAX_FILES}")
        try:
            result = await session.exec(command, timeout_sec=60)
        except Exception as exc:  # bridge.TaskError / Cancelled handled by caller types
            return f"clause index: file listing failed ({exc})"
        rels = [p.strip() for p in result.get("output", "").splitlines()
                if p.strip()]
        indexed = unreadable = 0
        for rel in rels:
            path = posixpath.normpath(posixpath.join(workdir, rel))
            try:
                raw = await session.read_file(path)
            except Exception:
                unreadable += 1
                continue
            if b"\x00" in raw[:4096]:
                continue  # binary despite the extension
            indexed += self.add_document(
                rel[2:] if rel.startswith("./") else rel,
                raw.decode("utf-8", "replace"))
        note = f", {unreadable} unreadable" if unreadable else ""
        return (f"clause index: {len(self.documents)} documents, "
                f"{indexed} chunks from {len(rels)} candidate files{note}")
