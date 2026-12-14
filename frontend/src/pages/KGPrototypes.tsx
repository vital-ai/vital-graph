import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { Alert, Badge, Button, Pagination, Select, Spinner, TextInput } from 'flowbite-react';
import { HiEye, HiSearch, HiTemplate, HiTrash } from 'react-icons/hi';
import type {
  KGEntityPrototypeView, KGFramePrototypeView, KGPrototypeSearchHit,
} from '@vital-ai/vitalgraph-client';
import { vgClient } from '../services/ApiService';
import { useLatestRequest } from '../hooks/useLatestRequest';
import NavigationBreadcrumb from '../components/NavigationBreadcrumb';
import ConfirmDialog from '../components/ConfirmDialog';
import { shortenUri } from '../utils/QuadUtils';
import { protoParams } from '../utils/PrototypeQuads';

type Kind = 'frame' | 'entity';
type View = KGFramePrototypeView | KGEntityPrototypeView;

const DEFAULT_SPACE = 'sp_kg_types';

const isFrame = (v: View): v is KGFramePrototypeView => 'slots' in v;

const KGPrototypes: React.FC = () => {
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const space = params.get('space_id') || DEFAULT_SPACE;
  const graph = params.get('graph_id') || '';
  const kind = (params.get('kind') as Kind) || 'frame';

  const [spaceInput, setSpaceInput] = useState(space);
  const [graphInput, setGraphInput] = useState(graph);
  const [items, setItems] = useState<View[]>([]);
  const [hits, setHits] = useState<KGPrototypeSearchHit[] | null>(null);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(25);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [query, setQuery] = useState('');
  const [mode, setMode] = useState<'hybrid' | 'fts' | 'vector'>('hybrid');
  const [searchNote, setSearchNote] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<{ uri: string; label: string; force?: boolean; usedBy?: string[] } | null>(null);
  const beginRequest = useLatestRequest();

  const setWhere = (patch: Record<string, string>) => {
    const next = new URLSearchParams(params);
    Object.entries(patch).forEach(([k, v]) => (v ? next.set(k, v) : next.delete(k)));
    setParams(next);
    setPage(1);
    setHits(null);
    setSearchNote(null);
  };

  const load = useCallback(async () => {
    const isStale = beginRequest();
    setLoading(true);
    setError(null);
    try {
      const r = await vgClient.kgprototypes.listPrototypes(space, {
        kind, graphId: graph || undefined, pageSize, offset: (page - 1) * pageSize,
        includeResults: false,   // the list shows views; the stored quads are the editor's
      });
      if (isStale()) return;
      if (r.status === 'query_failed' || r.error_code) {
        setError(r.message || r.error_message || 'Failed to load prototypes');
        setItems([]);
        setTotal(0);
      } else {
        setItems(r.prototypes);
        setTotal(r.total_count);
      }
    } catch (e) {
      if (!isStale()) setError(`Failed to load prototypes: ${e}`);
    } finally {
      if (!isStale()) setLoading(false);
    }
  }, [space, graph, kind, page, pageSize, beginRequest]);

  useEffect(() => { if (hits === null) load(); }, [load, hits]);

  const search = async () => {
    if (!query.trim()) return;
    setLoading(true);
    setError(null);
    try {
      const r = await vgClient.kgprototypes.searchPrototypes(space, query.trim(), {
        kind, graphId: graph || undefined, mode, limit: 25, includePrototypes: true,
      });
      if (r.status === 'invalid_request' || r.status === 'query_failed') {
        setError(r.message || 'Search failed');
        return;
      }
      // A space without the KG type search index: the server matched type names instead
      setSearchNote(r.mode === 'name' ? (r.message || 'No type search index here; matched type names instead.') : null);
      setHits(r.hits);
      setItems(r.prototypes);
    } catch (e) {
      setError(`Search failed: ${e}`);
    } finally {
      setLoading(false);
    }
  };

  const remove = async () => {
    if (!deleting) return;
    const { uri, force } = deleting;
    try {
      const r = kind === 'frame'
        ? await vgClient.kgprototypes.deleteFramePrototype(space, uri, { graphId: graph || undefined, force })
        : await vgClient.kgprototypes.deleteEntityPrototype(space, uri, { graphId: graph || undefined });
      if (r.status === 'invalid_request' && r.referenced_by?.length) {
        setDeleting({ ...deleting, force: true, usedBy: r.referenced_by });   // ask again, offering force
        return;
      }
      if (r.status !== 'deleted') setError(r.message || `Delete failed (${r.status})`);
      setDeleting(null);
      setHits(null);
      load();
    } catch (e) {
      setError(`Delete failed: ${e}`);
      setDeleting(null);
    }
  };

  const scoreOf = useMemo(() => {
    const m = new Map<string, number | null | undefined>();
    (hits || []).forEach(h => m.set(h.prototype_uri, h.score));
    return m;
  }, [hits]);

  const totalPages = Math.max(1, Math.ceil(total / pageSize));
  const detailPath = (uri: string) =>
    `/kg-prototypes/${kind}?${protoParams(space, graph || undefined, { uri })}`;

  return (
    <div className="space-y-4" data-testid="kg-prototypes-page">
      <NavigationBreadcrumb currentPageName="KG Prototypes" currentPageIcon={HiTemplate} />
      <p className="text-sm text-gray-500 dark:text-gray-400">
        Prototypes describe how a type is composed: an entity prototype's frames, a frame prototype's slots, in
        order, with cardinality and constraints. A type may have several prototypes (scenarios).
      </p>

      <div className="flex flex-col md:flex-row gap-2 items-end">
        <div className="w-full md:w-56">
          <label className="text-xs text-gray-500">Space</label>
          <TextInput sizing="sm" value={spaceInput} onChange={e => setSpaceInput(e.target.value)} />
        </div>
        <div className="flex-1">
          <label className="text-xs text-gray-500">Graph (empty: the space's types graph)</label>
          <TextInput sizing="sm" value={graphInput} placeholder="urn:…:types"
                     onChange={e => setGraphInput(e.target.value)} />
        </div>
        <Button size="sm" color="light" onClick={() => setWhere({ space_id: spaceInput.trim() || DEFAULT_SPACE, graph_id: graphInput.trim() })}>
          Open
        </Button>
      </div>

      <div className="border-b border-gray-200 dark:border-gray-700">
        <nav className="-mb-px flex space-x-6" aria-label="Prototype kinds">
          {(['frame', 'entity'] as Kind[]).map(k => (
            <button key={k} onClick={() => setWhere({ kind: k })}
                    className={`py-2 px-1 border-b-2 font-medium text-sm ${kind === k
                      ? 'border-blue-500 text-blue-600 dark:text-blue-500'
                      : 'border-transparent text-gray-500 hover:text-gray-700'}`}>
              {k === 'frame' ? 'Frame Prototypes' : 'Entity Prototypes'}
            </button>
          ))}
        </nav>
      </div>

      <div className="flex flex-col sm:flex-row gap-2">
        <div className="flex-1">
          <TextInput icon={HiSearch} placeholder={`Search ${kind} prototypes by their type…`} value={query}
                     onChange={e => setQuery(e.target.value)} onKeyDown={e => e.key === 'Enter' && search()} />
        </div>
        <Select className="w-32" value={mode} onChange={e => setMode(e.target.value as typeof mode)}>
          <option value="hybrid">Hybrid</option>
          <option value="fts">Full-text</option>
          <option value="vector">Vector</option>
        </Select>
        <Button size="sm" color="blue" onClick={search} disabled={!query.trim()}><HiSearch className="h-4 w-4" /></Button>
        {hits !== null && <Button size="sm" color="light" onClick={() => { setHits(null); setQuery(''); setSearchNote(null); }}>Clear</Button>}
        {hits === null && (
          <Select className="w-32" value={pageSize} onChange={e => { setPageSize(parseInt(e.target.value)); setPage(1); }}>
            {[10, 25, 50, 100].map(n => <option key={n} value={n}>{n} / page</option>)}
          </Select>
        )}
      </div>

      {error && <Alert color="failure" onDismiss={() => setError(null)}>{error}</Alert>}
      {hits !== null && searchNote && <Alert color="info" data-testid="search-note">{searchNote}</Alert>}
      {loading && <div className="flex justify-center py-10"><Spinner size="xl" /></div>}

      {!loading && items.length === 0 && !error && (
        <div className="text-center py-14 text-gray-500">
          <HiTemplate className="w-14 h-14 mx-auto mb-3 text-gray-300" />
          <p className="font-medium">{hits !== null ? 'No matching prototypes' : `No ${kind} prototypes in this graph`}</p>
        </div>
      )}

      {!loading && items.length > 0 && (
        <div className="overflow-x-auto rounded-lg border border-gray-200 dark:border-gray-700">
          <table className="w-full text-sm text-left" data-testid="prototype-table">
            <thead className="text-xs text-gray-500 uppercase bg-gray-50 dark:bg-gray-800">
              <tr>
                <th className="px-4 py-3">{kind === 'frame' ? 'Frame type' : 'Entity type'}</th>
                <th className="px-4 py-3">Prototype</th>
                {kind === 'frame'
                  ? <><th className="px-4 py-3">Slots</th><th className="px-4 py-3">Required</th><th className="px-4 py-3">Arity</th></>
                  : <th className="px-4 py-3">Frames</th>}
                {hits !== null && !searchNote && <th className="px-4 py-3">Score</th>}
                <th className="px-4 py-3 w-20"></th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-200 dark:divide-gray-700">
              {items.map(v => {
                const uri = isFrame(v) ? v.frame_prototype_uri : v.entity_prototype_uri;
                const type = isFrame(v) ? v.frame_type : v.entity_type;
                return (
                  <tr key={uri} className="bg-white dark:bg-gray-900 hover:bg-gray-50 dark:hover:bg-gray-800">
                    <td className="px-4 py-2.5">
                      <p className="font-medium text-gray-900 dark:text-white">{type?.name || shortenUri(type?.uri || '')}</p>
                      {type && !type.resolved && <Badge color="warning" size="xs">type in another graph</Badge>}
                    </td>
                    <td className="px-4 py-2.5 text-xs font-mono text-gray-500 max-w-xs truncate" title={uri}>{v.name || uri}</td>
                    {isFrame(v) ? (
                      <>
                        <td className="px-4 py-2.5">{v.slots.length}</td>
                        <td className="px-4 py-2.5">{v.slots.filter(s => s.min >= 1).length}</td>
                        <td className="px-4 py-2.5">
                          <Badge color={v.arity === 2 ? 'success' : v.arity > 2 ? 'info' : 'gray'} size="xs">
                            {v.arity === 0 ? 'none' : v.arity === 1 ? 'unary' : v.arity === 2 ? 'binary' : `${v.arity}-ary`}
                            {!v.arity_complete && '?'}
                          </Badge>
                        </td>
                      </>
                    ) : <td className="px-4 py-2.5">{v.frames.length}</td>}
                    {hits !== null && !searchNote && <td className="px-4 py-2.5 text-xs">{scoreOf.get(uri)?.toFixed(3) ?? '-'}</td>}
                    <td className="px-4 py-2.5">
                      <div className="flex gap-1">
                        <button title="View" onClick={() => navigate(detailPath(uri))}
                                className="p-1 rounded text-gray-400 hover:text-blue-500"><HiEye className="h-4 w-4" /></button>
                        <button title="Delete" onClick={() => setDeleting({ uri, label: type?.name || uri })}
                                className="p-1 rounded text-gray-400 hover:text-red-500"><HiTrash className="h-4 w-4" /></button>
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {hits === null && totalPages > 1 && (
        <div className="flex justify-center">
          <Pagination currentPage={page} totalPages={totalPages} onPageChange={setPage} showIcons />
        </div>
      )}

      <ConfirmDialog
        open={!!deleting}
        onConfirm={remove}
        onCancel={() => setDeleting(null)}
        title={deleting?.force ? 'Frame prototype in use' : `Delete ${kind} prototype`}
        confirmLabel={deleting?.force ? 'Unlink and delete' : 'Delete'}
        variant="danger"
        detail={deleting && (
          <>
            <p className="font-medium text-gray-800 dark:text-gray-200">{deleting.label}</p>
            <p className="text-gray-400 break-all">{deleting.uri}</p>
            {kind === 'entity' && <p className="mt-2 text-sm">Its frame prototypes are kept.</p>}
            {deleting.usedBy && (
              <p className="mt-2 text-sm">Used by {deleting.usedBy.length} entity prototype(s):{' '}
                {deleting.usedBy.map(shortenUri).join(', ')}. Deleting removes those links.</p>
            )}
          </>
        )}
      />
    </div>
  );
};

export default KGPrototypes;
