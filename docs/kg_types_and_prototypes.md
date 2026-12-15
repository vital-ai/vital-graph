# KG types and prototypes in any space — client guide

KG types (`KGEntityType`, `KGFrameType`, `KGSlotType`, …) and KG prototypes are
ordinary graph objects. They can live in the global `sp_kg_types` space or in
any space and graph, for example an application's per-account types graph
beside that account's data graph, so the two can be joined in SPARQL.

## 1. Where types live

| Write with | Goes to |
|---|---|
| `POST /api/graphs/kgtypes?space_id=S` (Python `client.kgtypes`, TS `client.kgtypes`) | the space's **types graph**, `urn:vitalgraph:S:kg_types` (`sp_kg_types` too) |
| `POST /api/graphs/objects?space_id=S&graph_id=G` | any graph `G` |

`/kgtypes` **writes** go only to the types graph; write types in other graphs
with `/objects`.

`/kgtypes` **reads** take an optional `graph_id` for any graph, such as one
account's types graph in a shared space:
- `GET /api/graphs/kgtypes` (list; by `uri` or `uri_list`);
- `GET /api/graphs/kgtypes/search`;
- `GET /api/graphs/kgtypes/documentation`.

In Python, `get_kgtype`, `get_kgtypes_by_uris`, `list_kgtypes`, `search_types`
and `get_type_documentation` take `graph_id=`. In TypeScript, `get`,
`getByUris`, `list` and `getDocumentation` take `graphId`, and `search` takes
`options.graph_id`.

Without `graph_id`:
- list and get read the types graph;
- search and documentation cover every graph of the space, as before.

## 2. Type search in a space

Type search (`/kgtypes/search`, the `vg:hybridSearch` / `vg:textSearch` /
`vg:vectorSimilarity` SPARQL functions over types, and
`/kgprototypes/search`) reads the space's `kgtype_default` vector index, FTS
index and search mappings.

- **`sp_kg_types` has them already.**
- **Any other space: set them up once** with one call. It is safe to repeat.

```python
r = await client.kgtypes.setup_search("acct_space")
# r.status: "created" (set up now) | "already_exists" (nothing changed) | "store_failed"
# r.queued_subjects: KG types already in the space, queued for indexing
```

```typescript
const r = await client.kgtypes.setupSearch('acct_space');
```

```
POST /api/graphs/kgtypes/search-setup?space_id=acct_space
GET  /api/graphs/kgtypes/search-setup?space_id=acct_space   -> found (ready) | not_found
```

**What the setup call does:**
- Creates whatever is missing of the vector index, the FTS index and the four
  mappings, in one transaction. Concurrent calls are serialized per space.
- Queues every KG type already in the space, in any graph, for indexing.
  They become searchable within seconds. No separate reindex step is needed.
- Types written later are indexed as they are written.

**Permissions:** the same as writing KG types (space write; system-space write
for `sp_kg_types`).

**Without the setup:**
- `/kgtypes/search` and the `vg:` functions find nothing in that space.
- `/kgprototypes/search` still answers, by type **name** instead: the response
  has `mode: "name"`, hits have no score, and `message` says the index is
  missing.

### Ranking in hybrid mode

Hybrid type search, and hybrid prototype search, which ranks the same types,
adds a **name term** to each type's score: 0.15 × the share of the type name's
word stems that appear in the query. For example, "killing someone" against
`Killing` scores 1.0, and against `Suicide_attack` 0. A type's name is its
strongest relevance signal, and the long descriptions otherwise dominate. On a
labelled set of 24 everyday queries over FrameNet, this raised mean reciprocal
rank from 0.61 to 0.75. Vector and full-text modes are unchanged.

### Including a type's documentation

A type's documentation is a `KGDocument` linked from the type by an
`Edge_hasKGEdge`. `PUT /kgtypes/documentation` writes it that way, and so can
`/objects`. To make its text searchable as part of the type, switch it on per
space. It is off by default:

```python
await client.kgtypes.setup_search("acct_space", include_documentation=True)   # False switches it off
```

```typescript
await client.kgtypes.setupSearch('acct_space', { includeDocumentation: true });
```

**What the switch does:**
- It adds (or removes) `hasKGDocumentContent` as the last property of the
  space's kgtype mappings, and re-queues every type. The result is `updated`.
- After that, writing, editing or deleting the documentation re-indexes its
  type, whether through `/kgtypes/documentation` or `/objects` (the document, or
  its edge).
- `GET /kgtypes/search-setup` reports the setting as `documentation`.
- Long documentation is embedded only up to the model's input limit. Name and
  descriptions come first, so they always count. Full-text search covers all of
  it.

### Searching one graph

One setup covers every graph in the space. To search one graph, such as one
account's types graph, use **`/kgtypes/search` with `graph_id`**
(`search_types(space, q, search_mode="hybrid", graph_id=G)`). It scores exactly
as a search of the types graph or `sp_kg_types` does, **including the hybrid
name term**. Scores from two spaces are comparable when both spaces'
`kgtype_default` indexes have the same settings: model, dimensions, FTS
languages, `rank_normalization` (reported by `GET /api/fts-indexes`), and the
documentation setting.

Raw SPARQL can also scope to one graph with `GRAPH`. Note that `vg:hybridSearch`
is generic: it scores entities, frames, documents and types alike, and does
**not** include the type-name term. Its scores are therefore not comparable with
`/kgtypes/search` or `/kgprototypes/search`.

```sparql
PREFIX vg: <http://vital.ai/ontology/vitalgraph#>
PREFIX vc: <http://vital.ai/ontology/vital-core#>
PREFIX haley: <http://vital.ai/ontology/haley-ai-kg#>
SELECT ?type ?score WHERE {
  GRAPH <urn:acct:42:types> {
    ?type vc:vitaltype haley:KGFrameType .
    BIND(vg:hybridSearch(?type, "buying goods", "kgtype_default", 0.5) AS ?score)
    FILTER(BOUND(?score))
  }
} ORDER BY DESC(?score) LIMIT 10
```

Types loaded by **import** are not indexed (import suppresses index sync). Run
`/vector-indexes/reindex` and `/fts-indexes/populate` for the graph afterwards.

## 3. Prototypes

A prototype says how a type is composed:
- an entity prototype lists its frames, in order, with cardinality;
- a frame prototype lists its slots, in order, each bound to a slot type, with
  cardinality, semantic role and constraints.

A type may have **several prototypes**, one per scenario. Instances are linked
to prototypes only through their type.

| | Python `client.kgprototypes` | TS `client.kgprototypes` | REST `/api/graphs/kgprototypes…` |
|---|---|---|---|
| read | `get_entity_prototypes`, `get_frame_prototypes` (one of `uri` / `uri_list` / `*_type_uri`) | `getEntityPrototypes`, `getFramePrototypes` | `GET /entity`, `GET /frame` |
| list | `list_prototypes(kind=…)` | `listPrototypes` | `GET /api/graphs/kgprototypes?kind=…` (paged) |
| search | `search_prototypes(q, kind=…, mode=…)` | `searchPrototypes` | `GET /search` |
| write | `upsert_entity_prototype`, `upsert_frame_prototype` | `upsertEntityPrototype`, `upsertFramePrototype` | `POST /entity`, `POST /frame` |
| delete | `delete_entity_prototype`, `delete_frame_prototype(force=…)` | `deleteEntityPrototype`, `deleteFramePrototype` | `DELETE /entity`, `DELETE /frame` |

Every call takes `space_id`, plus an optional `graph_id`. Without `graph_id`
the space's types graph is used.

Reads return the views (`prototypes`) and, by default, the stored objects as
JSON quads (`results`), which an editor needs in order to save back.
`include_results=false` (Python `include_results=False`, TS
`includeResults: false`) returns the views only. For a page of 20 FrameNet
frame prototypes that is 0.17 MB instead of 0.91 MB.

**Writes replace the whole prototype.**
- Send the prototype and everything it owns. The server writes only the
  difference.
- Ownership:
  - a frame prototype owns its slot edges and slot prototypes;
  - an entity prototype owns only its frame edges;
  - types are never written by this API.
- Results:
  - `created`, `updated` or `no_op` (an identical repeat);
  - `invalid_request` lists every problem, and nothing is written;
  - `store_failed` on a lock timeout. Retry it.
- Edits made through `/objects` to prototype objects take the same per-prototype
  lock.

**Deletes do not cascade.**
- Deleting an entity prototype keeps its frame prototypes.
- Deleting a frame prototype that an entity prototype links is refused
  (`invalid_request` with `referenced_by`) unless `force=true`. With `force`,
  the links are removed as well.

**Order and cardinality:**
- Frame order is `hasListIndex` on the frame edge. Slot order is
  `hasKGSlotRoleSequence` on the slot edge.
- Cardinality is `hasKGMinCardinality` and `hasKGMaxCardinality` (no max means
  unbounded). A slot with min ≥ 1 is required.

## 4. Search and fuzzy mappings are identified by (index, mapping type, type URI)

A space has at most one search mapping, and one fuzzy mapping, per
(`index_name`, `mapping_type`, `type_uri`):

- `POST /api/search-mappings` and `POST /api/fuzzy-mappings` with an existing
  triple return that mapping unchanged, with `already_exists`. Use `PUT` to
  change it.
- Adding a property already on a mapping returns `already_exists` with the
  stored role and ordinal.

Re-running a setup script is therefore safe.
