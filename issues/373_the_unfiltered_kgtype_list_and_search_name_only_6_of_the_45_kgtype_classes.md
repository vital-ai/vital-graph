# 373 — The unfiltered KGType list and search name only 6 of the 45 KGType classes

## Status: OPEN 2026-12-21 (found 2026-12-19 by code reading; class count reproduced offline 2026-12-21). Reproduced on the dev stack 2026-12-21 (list and keyword search; the FTS search path not exercised).

## What

The unfiltered KGType listing and the unfiltered KGType search restrict
`vitaltype` to a hard-coded list of six classes: `KGType`, `KGEntityType`,
`KGFrameType`, `KGRelationType`, `KGSlotType`, `KGSlotRoleType`.

The pinned ontology (`vital-ai-haley-kg==0.1.27`) has 45 classes in the KGType
hierarchy (KGType plus 44 subclasses). A type of any of the other 39 classes,
for example a `KGToolType` or `KGDocumentType`, can be created through the
KGTypes API (create and update accept any `isinstance(obj, KGType)`,
`kgtypes_endpoint.py:620`, `:696`). It is then missing from an unfiltered
listing and search, and present only when filtered by its own `type_uri`.

The list was written against an early ontology; the ontology has grown under
it.

## Evidence

At HEAD, `vitalgraph/kg_impl/kgtypes_read_impl.py`:

- `:130-137` `ALL_KGTYPE_URIS`, six URIs.
- `:850` unfiltered list: `kgtype_uris = [type_uri] if type_uri else
  self.ALL_KGTYPE_URIS`.
- `:643` (`_search_types_vg`, FTS / vector / hybrid) and `:738`
  (`_search_types_keyword`): unfiltered search uses
  `VALUES ?vitaltype { …ALL_KGTYPE_URIS… }`.

The dynamic lookup already exists:
`ontology_manager.get_subclass_uri_list(KGType)` is used by
`kgtypes_update_impl.py:57-79` (`get_kgtype_vitaltypes`) and
`vectorization/vector_populator.py:133`.

Offline, against the installed ontology (vital-ai-haley-kg 0.1.27,
vital-ai-vitalsigns 0.1.57):

    get_subclass_uri_list(KGType): 45 (includes base: True)
    hard-coded: 6  missing from hard-coded list: 39
    KGActorType, KGAgentPublisherType, KGAgentSubmissionType, KGAgentType,
    KGAnnotationType, KGCalendarEventType, KGCategoryType,
    KGChatInteractionEventType, KGChatInteractionType, KGChatMessageType,
    KGCodeDocumentType, KGDocumentRepositoryType, KGDocumentType, KGEMailType,
    KGEventType, KGFileType, KGFlagType, KGGroupType, KGInstructionType,
    KGInteractionType, KGNoteDocumentType, KGOfficeType, KGOrganizationType,
    KGRatingSummaryType, KGRatingType, KGRelatedCategoryType, KGRequestType,
    KGResourceType, KGResponseType, KGRoomType, KGRunDocumentType, KGSearchType,
    KGStatsSummaryType, KGTagType, KGTaskType, KGTeamType, KGToolRequestType,
    KGToolResultType, KGToolType

Whether any space holds instances of the 39 classes today was not checked.

## Evidence on the dev stack (2026-12-21)

Dev stack (:8001, image built from the working tree 2026-12-21 11:02 UTC). In
a scratch space created and deleted through the API, one `KGEntityType` and
one `KGToolType` were created through `POST /api/graphs/kgtypes`, with
uuid-suffixed URIs:

- Unfiltered `GET /api/graphs/kgtypes` returns only the `KGEntityType`
  (`total_count` 1).
- `type_uri=http://vital.ai/ontology/haley-ai-kg#KGToolType` returns the
  `KGToolType`, and GET by its URI returns it.
- Unfiltered keyword search (`/kgtypes/search?q=probe`) returns only the
  `KGEntityType`. With `type=...#KGToolType`, it returns the tool type.
- FTS-mode search returned neither type, because the scratch space had no type
  search index. The `_search_types_vg` path (`:643`) was not exercised.

Both types were then deleted.

## Why it matters

A type that exists and can be fetched by URI does not appear when a user lists
or searches all types. Nothing errors. It gets worse with each ontology release
that adds a KGType subclass.

## Options

1. **Derive the list from the ontology.** Replace `ALL_KGTYPE_URIS` with
   `get_subclass_uri_list(KGType)` (plus the base), computed once and cached.
   Small. Same approach as `vector_populator` and `get_kgtype_vitaltypes`.
2. Keep a hard-coded list but add a unit test that it equals the ontology's
   subclass list. Catches drift; still needs a code change per release.

Option 1, with the test from option 2 asserting that the list used by the read
path matches the ontology.

## Tests

- Unit: the URI set used for unfiltered list/search equals
  `get_subclass_uri_list(KGType)` ∪ {KGType} (45 today).
- API (vg test stack): create one `KGEntityType` and one `KGToolType`. List with
  no `type_uri` and search with no type filter. Assert both appear.
