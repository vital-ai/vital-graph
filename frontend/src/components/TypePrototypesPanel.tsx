import React, { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { Spinner } from 'flowbite-react';
import { HiTemplate } from 'react-icons/hi';
import { vgClient } from '../services/ApiService';
import { shortenUri } from '../utils/QuadUtils';
import { protoParams } from '../utils/PrototypeQuads';

const KG = 'http://vital.ai/ontology/haley-ai-kg#';

interface Props {
  spaceId: string;
  typeUri: string;
  typeVitaltype: string;
  graphId?: string;
}

/** On a KG type's page: its prototypes (frame / entity types — several
 * prototypes per type are scenarios), or, for a slot type, the frame
 * prototypes that use it. */
const TypePrototypesPanel: React.FC<Props> = ({ spaceId, typeUri, typeVitaltype, graphId }) => {
  const kind = typeVitaltype === KG + 'KGFrameType' ? 'frame'
    : typeVitaltype === KG + 'KGEntityType' ? 'entity'
    : typeVitaltype === KG + 'KGSlotType' ? 'slot' : null;
  const [rows, setRows] = useState<{ uri: string; label: string; detail: string; kind: 'frame' | 'entity' }[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!kind) return;
    let cancelled = false;
    (async () => {
      setLoading(true);
      setError(null);
      try {
        if (kind === 'frame') {
          const r = await vgClient.kgprototypes.getFramePrototypes(spaceId, { typeUri, graphId, includeResults: false });
          if (!cancelled) setRows((r.prototypes || []).map(p => ({
            uri: p.frame_prototype_uri, label: p.name || shortenUri(p.frame_prototype_uri),
            detail: `${p.slots.length} slots, ${p.slots.filter(s => s.min >= 1).length} required`, kind: 'frame' as const })));
        } else if (kind === 'entity') {
          const r = await vgClient.kgprototypes.getEntityPrototypes(spaceId, { typeUri, graphId, includeResults: false });
          if (!cancelled) setRows((r.prototypes || []).map(p => ({
            uri: p.entity_prototype_uri, label: p.name || shortenUri(p.entity_prototype_uri),
            detail: `${p.frames.length} frames`, kind: 'entity' as const })));
        } else {
          const g = graphId ? `GRAPH <${graphId}>` : 'GRAPH ?g';
          const q = `PREFIX vc: <http://vital.ai/ontology/vital-core#>
PREFIX haley: <${KG}>
SELECT DISTINCT ?fp ?name WHERE { ${g} {
  ?sp haley:hasKGSlotType <${typeUri}> .
  ?se vc:hasEdgeDestination ?sp . ?se vc:vitaltype haley:Edge_hasKGSlotProtoType .
  ?se vc:hasEdgeSource ?fp .
  OPTIONAL { ?fp vc:hasName ?name }
} } ORDER BY ?fp LIMIT 200`;
          const r = await vgClient.sparql.query(spaceId, q);
          const bindings = ((r as unknown as { results?: { bindings?: Record<string, { value: string }>[] } })
            .results?.bindings) || [];
          if (!cancelled) setRows(bindings.map(b => ({
            uri: b.fp.value, label: b.name?.value || shortenUri(b.fp.value), detail: '', kind: 'frame' as const })));
        }
      } catch (e) {
        if (!cancelled) setError(String(e));
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => { cancelled = true; };
  }, [kind, spaceId, typeUri, graphId]);

  if (!kind) return null;
  const title = kind === 'slot' ? 'Used in frame prototypes' : 'Prototypes (scenarios)';
  return (
    <div className="rounded-lg border border-gray-200 dark:border-gray-700 p-4" data-testid="type-prototypes-panel">
      <h3 className="text-sm font-semibold mb-2 flex items-center gap-1"><HiTemplate className="h-4 w-4" />{title}</h3>
      {loading && <Spinner size="sm" />}
      {error && <p className="text-xs text-red-500">{error}</p>}
      {!loading && !error && rows.length === 0 && <p className="text-xs text-gray-500">None in this graph.</p>}
      <ul className="space-y-1">
        {rows.map(r => (
          <li key={r.uri} className="text-sm">
            <Link className="text-blue-600 hover:underline"
                  to={`/kg-prototypes/${r.kind}?${protoParams(spaceId, graphId, { uri: r.uri })}`}>{r.label}</Link>
            {r.detail && <span className="text-xs text-gray-500 ml-2">{r.detail}</span>}
          </li>
        ))}
      </ul>
    </div>
  );
};

export default TypePrototypesPanel;
