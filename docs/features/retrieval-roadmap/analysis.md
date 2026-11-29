# Retrieval tool development options

**TODO #13** - Options for extending the hcr MCP tool set. Not a commitment to
implement them.

## Status

Each item below is **pending decision**. Nothing here is scheduled or promised.
The list records directions that could make agents find code faster or with
fewer follow-up file reads; whether and in which order to build them is a
separate decision per item.

Today hcr exposes `search_rag` (hybrid dense + sparse search with symbol
boosting) and `get_index_state` (indexed commit and freshness). The options
below extend that surface.

## Options

### A. Exact symbol lookup

**Idea:** A tool (for example `get_symbol`) that takes a symbol name and
returns its definition and body in one call, optionally with neighbouring
symbols (enclosing class, overloads).

**What it would give hcr:** Symbol lookup already happens *inside* hybrid
search (`SYMBOL_LOOKUP_K`), but the agent cannot ask for one named symbol and
get its definition plus body directly. When the agent already knows the name,
a dedicated tool would cut follow-up file reads.

Related, not the same: [TODO #4](../mcp-additional-tools/analysis.md) proposes
extra search tools filtered by `node_type` (`search_method_decl`,
`search_method_def`, and similar). That is typed search, not exact name ->
definition + body.

**Effort / risk (estimate):** Medium. The indexer already stores
symbol-bearing chunks; a new MCP tool and a precise name index (plus tests for
overloads and the same name in many files) are the main work. Risk: agents may
over-use the exact tool and skip hybrid search when the name is wrong or
ambiguous.

**Status:** pending decision

### B. Indexed grep with a path filter

**Idea:** A regex / literal grep over the indexed tree, with a path prefix or
glob filter (for example `path_prefix`, `path_globs`) to narrow the scope.

**What it would give hcr:** Agents already combine `search_rag` with raw file
reads. A first-class, path-scoped grep over the indexed tree would let them
pin a pattern to a directory without leaving the MCP tools or grepping a full
working copy.

**Effort / risk (estimate):** Low to medium if built on the files already
walked by the indexer (or on a maintained text index). Risk: overlap with
BM25 and with the agent simply using ripgrep; the tool description needs to
make it obvious when a literal or regex pattern is the right choice.

**Status:** pending decision

### C. Coverage / retrieval confidence and an index stamp on every result

**Idea:** Search responses carry:

- an explicit abstain / "not covered" signal (for example
  `abstain_code: not_covered`) with a hint such as "path outside indexed
  prefixes - read the file directly";
- a `retrieval_confidence` value;
- an `as_of` stamp (branch, index commit, fresh/stale) on every result.

**What it would give hcr:** hcr already exposes the indexed commit and
freshness through `get_index_state`, but not per-hit coverage or confidence,
and not an explicit "this path is outside the index" signal on search hits.
With these signals there would be fewer confident answers over stale or
unindexed paths, agents could fall back to reading the file, and a commit
stamp on each result makes it obvious when the index lags the working tree.

**Effort / risk (estimate):** Low for surfacing existing manifest and commit
data on every search response. Medium for a reliable abstain/coverage signal
(defining "not covered", calibrating confidence). Risk: a noisy confidence
score that agents treat as ground truth.

**Status:** pending decision

### D. Compiler-accurate call graph (SCIP) with callers / impact

**Idea:** Build a call graph from SCIP indexes (scip-python, scip-typescript,
scip-clang, scip-go, ...; edges such as calls, overrides, inherits) and expose
tools for callers, callees and change impact.

**Already under research in this project:** This is an existing research
topic, not a scheduled work item. The related in-repo plan is
[TODO #11](../structural-metadata-graph/analysis.md): structured metadata in
Qdrant payloads from AST readers already run at index time, with a graph
database only if multi-hop traversal is proven necessary. TODO #11 is
AST-based and cheaper; SCIP is compiler-accurate but covers only a language
subset - there is no official SCIP indexer for Delphi/Pascal. Whether to go
beyond AST to SCIP is a separate decision and should not be started in
parallel with Phase 1 of TODO #11 without an explicit choice about how the
two relate.

**What it would give hcr:** More reliable "who calls this?" / impact answers
than hybrid search and AST-only `calls` lists can guarantee, especially
across files and after overloads or inheritance.

**Effort / risk (estimate):** High. Extra indexers, language-coverage gaps
(Pascal/Delphi would still need another edge source), operational cost, and
overlap with TODO #11.

**Status:** pending decision (research topic already open)

### E. Optional, low priority: LLM answer synthesis and chunk descriptions

**Idea:**

- An answer tool that synthesises a short answer with `path:line` citations
  and a full/partial coverage flag.
- Index-time chunk descriptions: an LLM one-liner prepended to each chunk
  before embedding.

**What it would give hcr:** An optional synthesis tool and optional
index-time context for embeddings. Both require an LLM (local or hosted).
Without one, the answer tool can only return citations.

**Effort / risk (estimate):** Medium-high: LLM dependency at query and/or
index time, added latency per call, indexing time for descriptions on large
repositories, and the quality of a small local model vs a hosted one. Risk:
a slower default path for no clear gain in code-localisation accuracy, so
these are low priority and should stay opt-in.

**Status:** pending decision - low priority
