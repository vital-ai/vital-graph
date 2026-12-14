import React, { useCallback, useEffect, useState } from 'react';
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { Alert, Badge, Button, Spinner, TextInput } from 'flowbite-react';
import {
  HiArrowDown, HiArrowUp, HiPencil, HiPlus, HiTemplate, HiTrash, HiX,
} from 'react-icons/hi';
import type {
  KGEntityPrototypeView, KGFramePrototypeView, KGPrototypeTypeRef, KGSlotPrototypeView, JsonQuad,
} from '@vital-ai/vitalgraph-client';
import { vgClient } from '../services/ApiService';
import NavigationBreadcrumb from '../components/NavigationBreadcrumb';
import { shortenUri } from '../utils/QuadUtils';
import { kgTypePath } from '../utils/KGTypeLinks';
import {
  childUri, entitySaveQuads, frameSaveQuads, type FrameLinkEdit, type SlotEdit, type WireQuad,
  protoParams,
} from '../utils/PrototypeQuads';

type Kind = 'frame' | 'entity';

const TypeLink: React.FC<{ t?: KGPrototypeTypeRef | null; space: string; graph?: string }> = ({ t, space, graph }) => {
  if (!t) return <span className="text-gray-400">-</span>;
  const label = t.name || shortenUri(t.uri);
  if (!t.resolved) {
    return <span title={t.uri} className="font-mono text-xs">{shortenUri(t.uri)}{' '}
      <Badge color="warning" size="xs" className="inline">elsewhere</Badge></span>;
  }
  return <Link className="text-blue-600 hover:underline" title={t.uri}
               to={kgTypePath(space, t.uri, graph)}>{label}</Link>;
};

const card = (max: number | null | undefined, min: number) =>
  `${min}..${max === null || max === undefined ? '∗' : max}`;

const KGPrototypeDetail: React.FC = () => {
  const { kind } = useParams<{ kind: Kind }>();
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const space = params.get('space_id') || 'sp_kg_types';
  const graph = params.get('graph_id') || undefined;
  const uri = params.get('uri') || '';

  const [view, setView] = useState<KGFramePrototypeView | KGEntityPrototypeView | null>(null);
  const [stored, setStored] = useState<WireQuad[]>([]);
  const [graphUsed, setGraphUsed] = useState<string | undefined>(graph);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [editing, setEditing] = useState(false);
  const [slots, setSlots] = useState<SlotEdit[]>([]);
  const [links, setLinks] = useState<FrameLinkEdit[]>([]);
  const [newRef, setNewRef] = useState('');
  const [saving, setSaving] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const opts = { graphId: graph, uri, includeDocumentation: true };
      const r = kind === 'entity'
        ? await vgClient.kgprototypes.getEntityPrototypes(space, opts)
        : await vgClient.kgprototypes.getFramePrototypes(space, opts);
      if (!r.prototypes?.length) {
        setError(r.message || `No ${kind} prototype ${uri}`);
        setView(null);
        return;
      }
      setView(r.prototypes[0]);
      setStored(r.results);
      setGraphUsed(r.graph_id);
    } catch (e) {
      setError(`Failed to load: ${e}`);
    } finally {
      setLoading(false);
    }
  }, [kind, space, graph, uri]);

  useEffect(() => { load(); }, [load]);

  const startEdit = () => {
    if (!view) return;
    if ('slots' in view) {
      setSlots(view.slots.map(s => ({
        edgeUri: s.edge_uri, slotProtoUri: s.slot_prototype_uri || '', slotTypeUri: s.slot_type?.uri || '',
        min: s.min, max: s.max ?? null,
      })));
    } else {
      setLinks(view.frames.map(f => ({
        edgeUri: f.edge_uri || '', frameProtoUri: f.frame_prototype_uri, min: f.min ?? 0, max: f.max ?? null,
      })));
    }
    setNewRef('');
    setEditing(true);
  };

  const move = <T,>(list: T[], i: number, d: number): T[] => {
    const j = i + d;
    if (j < 0 || j >= list.length) return list;
    const next = [...list];
    [next[i], next[j]] = [next[j], next[i]];
    return next;
  };

  const save = async () => {
    setSaving(true);
    setError(null);
    try {
      const quads: JsonQuad[] = kind === 'entity'
        ? entitySaveQuads(stored, uri, links, graphUsed)
        : frameSaveQuads(stored, uri, slots, graphUsed);
      const r = kind === 'entity'
        ? await vgClient.kgprototypes.upsertEntityPrototype(space, quads, { graphId: graphUsed })
        : await vgClient.kgprototypes.upsertFramePrototype(space, quads, { graphId: graphUsed });
      if (r.status === 'invalid_request') {
        setError(`Not saved: ${(r.errors || []).join('; ') || r.message}`);
        return;
      }
      if (r.status === 'store_failed' || r.error_code) {
        setError(r.message || r.error_message || 'Save failed');
        return;
      }
      setNotice(r.status === 'no_op' ? 'No changes.' : `Saved (${r.added_count} added, ${r.removed_count} removed).`);
      setEditing(false);
      load();
    } catch (e) {
      setError(`Save failed: ${e}`);
    } finally {
      setSaving(false);
    }
  };

  const otherPath = (k: Kind, u: string) => `/kg-prototypes/${k}?${protoParams(space, graphUsed, { uri: u })}`;

  if (loading) return <div className="flex justify-center py-16"><Spinner size="xl" /></div>;

  const frame = view && 'slots' in view ? view : null;
  const entity = view && 'frames' in view ? view : null;
  const typeRef = frame ? frame.frame_type : entity?.entity_type;

  return (
    <div className="space-y-4" data-testid="kg-prototype-detail">
      <NavigationBreadcrumb
        parentPageName="KG Prototypes" parentPageIcon={HiTemplate}
        parentPagePath={`/kg-prototypes?${protoParams(space, graph, { kind: kind || 'frame' })}`}
        currentPageName={typeRef?.name || shortenUri(uri)} currentPageIcon={HiTemplate} />

      {error && <Alert color="failure" onDismiss={() => setError(null)}>{error}</Alert>}
      {notice && <Alert color="success" onDismiss={() => setNotice(null)}>{notice}</Alert>}

      {view && (
        <div className="rounded-lg border border-gray-200 dark:border-gray-700 p-4 space-y-1">
          <div className="flex items-center justify-between">
            <h2 className="text-lg font-semibold text-gray-900 dark:text-white">
              {kind === 'entity' ? 'Entity' : 'Frame'} prototype: {view.name || shortenUri(uri)}
            </h2>
            {!editing
              ? <Button size="xs" color="light" onClick={startEdit}><HiPencil className="mr-1 h-4 w-4" />Edit</Button>
              : <div className="flex gap-2">
                  <Button size="xs" color="blue" onClick={save} disabled={saving}>{saving ? 'Saving…' : 'Save'}</Button>
                  <Button size="xs" color="light" onClick={() => setEditing(false)}><HiX className="h-4 w-4" /></Button>
                </div>}
          </div>
          <p className="text-xs font-mono text-gray-400 break-all">{uri}</p>
          <p className="text-sm">{kind === 'entity' ? 'Entity type' : 'Frame type'}: <TypeLink t={typeRef} space={space} graph={graphUsed} /></p>
          {frame && (
            <p className="text-sm">Arity:{' '}
              <Badge color="indigo" size="xs" className="inline">
                {frame.arity}{frame.arity_complete ? '' : '+? (a slot type is in another graph)'}
              </Badge>
            </p>
          )}
          {view.version && <p className="text-xs text-gray-500">Version {view.version}</p>}
          {view.notes && <p className="text-sm text-gray-600 dark:text-gray-300">{view.notes}</p>}
          <p className="text-xs text-gray-400">Graph: {graphUsed}</p>
        </div>
      )}

      {frame && !editing && (
        <div className="overflow-x-auto rounded-lg border border-gray-200 dark:border-gray-700">
          <table className="w-full text-sm text-left" data-testid="slot-table">
            <thead className="text-xs uppercase text-gray-500 bg-gray-50 dark:bg-gray-800">
              <tr><th className="px-3 py-2">#</th><th className="px-3 py-2">Slot type</th><th className="px-3 py-2">Value</th>
                <th className="px-3 py-2">Card.</th><th className="px-3 py-2">Role</th><th className="px-3 py-2">Constraints</th>
                <th className="px-3 py-2">Notes</th></tr>
            </thead>
            <tbody className="divide-y divide-gray-200 dark:divide-gray-700">
              {frame.slots.map((s: KGSlotPrototypeView) => (
                <tr key={s.edge_uri} className={s.min >= 1 ? 'bg-blue-50/40 dark:bg-blue-900/10' : ''}>
                  <td className="px-3 py-2">{s.sequence ?? '-'}</td>
                  <td className="px-3 py-2"><TypeLink t={s.slot_type} space={space} graph={graphUsed} />{s.min >= 1 && <Badge color="blue" size="xs" className="inline ml-1">required</Badge>}</td>
                  <td className="px-3 py-2 text-xs">{shortenUri(s.slot_type?.slot_class || '') || '-'}</td>
                  <td className="px-3 py-2 font-mono text-xs">{card(s.max, s.min)}</td>
                  <td className="px-3 py-2 text-xs">{s.role ? shortenUri(s.role) : '-'}
                    {s.participation && <Badge color="purple" size="xs" className="inline ml-1">{shortenUri(s.participation).replace('KGParticipationType_', '')}</Badge>}</td>
                  <td className="px-3 py-2 text-xs">
                    {s.allowed_entity_types.length > 0 && <div>types: {s.allowed_entity_types.map(shortenUri).join(', ')}</div>}
                    {s.allowed_values.length > 0 && <div>values: {s.allowed_values.join(', ')}</div>}
                    {s.allowed_value_taxonomy && <div>taxonomy: {shortenUri(s.allowed_value_taxonomy)}</div>}
                    {s.constraints && <div className="font-mono">{s.constraints}</div>}
                  </td>
                  <td className="px-3 py-2 text-xs text-gray-500 max-w-xs">{s.notes || ''}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {frame && editing && (
        <div className="space-y-2" data-testid="slot-editor">
          {slots.map((s, i) => (
            <div key={s.edgeUri} className="flex flex-wrap items-center gap-2 border rounded p-2 border-gray-200 dark:border-gray-700">
              <span className="w-6 text-gray-500">{i + 1}</span>
              <span className="flex-1 text-sm font-mono truncate" title={s.slotTypeUri}>{shortenUri(s.slotTypeUri)}{s.isNew && ' (new)'}</span>
              <label className="text-xs">min</label>
              <TextInput sizing="sm" className="w-16" type="number" min={0} value={s.min}
                         onChange={e => setSlots(slots.map((x, j) => j === i ? { ...x, min: Math.max(0, parseInt(e.target.value) || 0) } : x))} />
              <label className="text-xs">max</label>
              <TextInput sizing="sm" className="w-16" type="number" min={1} placeholder="∗" value={s.max ?? ''}
                         onChange={e => setSlots(slots.map((x, j) => j === i ? { ...x, max: e.target.value === '' ? null : Math.max(1, parseInt(e.target.value) || 1) } : x))} />
              <button title="Up" onClick={() => setSlots(move(slots, i, -1))}><HiArrowUp className="h-4 w-4" /></button>
              <button title="Down" onClick={() => setSlots(move(slots, i, 1))}><HiArrowDown className="h-4 w-4" /></button>
              <button title="Remove" className="text-red-500" onClick={() => setSlots(slots.filter((_, j) => j !== i))}><HiTrash className="h-4 w-4" /></button>
            </div>
          ))}
          <div className="flex gap-2">
            <TextInput sizing="sm" className="flex-1" placeholder="Slot type URI to add" value={newRef}
                       onChange={e => setNewRef(e.target.value)} />
            <Button size="xs" color="light" disabled={!newRef.trim()} onClick={() => {
              setSlots([...slots, { edgeUri: childUri(uri, 'slot-edge'), slotProtoUri: childUri(uri, 'slot'),
                                   slotTypeUri: newRef.trim(), min: 0, max: null, isNew: true }]);
              setNewRef('');
            }}><HiPlus className="mr-1 h-4 w-4" />Add slot</Button>
          </div>
          <p className="text-xs text-gray-400">Order, cardinality and slots are saved as one prototype; properties not shown here are kept.</p>
        </div>
      )}

      {entity && !editing && (
        <div className="overflow-x-auto rounded-lg border border-gray-200 dark:border-gray-700">
          <table className="w-full text-sm text-left" data-testid="frame-table">
            <thead className="text-xs uppercase text-gray-500 bg-gray-50 dark:bg-gray-800">
              <tr><th className="px-3 py-2">#</th><th className="px-3 py-2">Frame type</th><th className="px-3 py-2">Card.</th>
                <th className="px-3 py-2">Slots</th><th className="px-3 py-2">Required slots</th><th className="px-3 py-2"></th></tr>
            </thead>
            <tbody className="divide-y divide-gray-200 dark:divide-gray-700">
              {entity.frames.map(f => (
                <tr key={f.edge_uri || f.frame_prototype_uri}>
                  <td className="px-3 py-2">{f.list_index ?? '-'}</td>
                  <td className="px-3 py-2"><TypeLink t={f.frame_type} space={space} graph={graphUsed} /></td>
                  <td className="px-3 py-2 font-mono text-xs">{card(f.max, f.min ?? 0)}</td>
                  <td className="px-3 py-2">{f.slots?.length ?? 0}</td>
                  <td className="px-3 py-2 text-xs">{(f.slots || []).filter(s => s.min >= 1).map(s => s.slot_type?.name || shortenUri(s.slot_type?.uri || '')).join(', ') || '-'}</td>
                  <td className="px-3 py-2"><Link className="text-blue-600 text-xs hover:underline" to={otherPath('frame', f.frame_prototype_uri)}>frame prototype →</Link></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {entity && editing && (
        <div className="space-y-2" data-testid="frame-editor">
          {links.map((l, i) => (
            <div key={l.edgeUri} className="flex flex-wrap items-center gap-2 border rounded p-2 border-gray-200 dark:border-gray-700">
              <span className="w-6 text-gray-500">{i}</span>
              <span className="flex-1 text-sm font-mono truncate" title={l.frameProtoUri}>{shortenUri(l.frameProtoUri)}{l.isNew && ' (new)'}</span>
              <label className="text-xs">min</label>
              <TextInput sizing="sm" className="w-16" type="number" min={0} value={l.min}
                         onChange={e => setLinks(links.map((x, j) => j === i ? { ...x, min: Math.max(0, parseInt(e.target.value) || 0) } : x))} />
              <label className="text-xs">max</label>
              <TextInput sizing="sm" className="w-16" type="number" min={1} placeholder="∗" value={l.max ?? ''}
                         onChange={e => setLinks(links.map((x, j) => j === i ? { ...x, max: e.target.value === '' ? null : Math.max(1, parseInt(e.target.value) || 1) } : x))} />
              <button title="Up" onClick={() => setLinks(move(links, i, -1))}><HiArrowUp className="h-4 w-4" /></button>
              <button title="Down" onClick={() => setLinks(move(links, i, 1))}><HiArrowDown className="h-4 w-4" /></button>
              <button title="Unlink" className="text-red-500" onClick={() => setLinks(links.filter((_, j) => j !== i))}><HiTrash className="h-4 w-4" /></button>
            </div>
          ))}
          <div className="flex gap-2">
            <TextInput sizing="sm" className="flex-1" placeholder="Frame prototype URI to link" value={newRef}
                       onChange={e => setNewRef(e.target.value)} />
            <Button size="xs" color="light" disabled={!newRef.trim()} onClick={() => {
              setLinks([...links, { edgeUri: childUri(uri, 'frame-edge'), frameProtoUri: newRef.trim(), min: 0, max: null, isNew: true }]);
              setNewRef('');
            }}><HiPlus className="mr-1 h-4 w-4" />Link frame</Button>
          </div>
          <p className="text-xs text-gray-400">Unlinking removes the link only; the frame prototype is kept.</p>
        </div>
      )}

      {view?.documentation && (
        <div className="rounded-lg border border-gray-200 dark:border-gray-700 p-4">
          <h3 className="text-sm font-semibold mb-2">Type guide</h3>
          <pre className="whitespace-pre-wrap text-sm text-gray-700 dark:text-gray-300">{view.documentation}</pre>
        </div>
      )}

      <div><Button size="xs" color="light" onClick={() => navigate(-1)}>Back</Button></div>
    </div>
  );
};

export default KGPrototypeDetail;
