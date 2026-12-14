import { describe, expect, it } from 'vitest';
import { kgTypePath } from './KGTypeLinks';

describe('kgTypePath', () => {
  const t = 'urn:t:a#b';
  it('opens a type in sp_kg_types on the global KG type page', () => {
    expect(kgTypePath('sp_kg_types', t)).toBe(`/kg-types/${encodeURIComponent(t)}?mode=view`);
    expect(kgTypePath(undefined, t, 'urn:vitalgraph:sp_kg_types:kg_types')).toBe(`/kg-types/${encodeURIComponent(t)}?mode=view`);
  });
  it("opens a type in another space's types graph on that space's KG type page", () => {
    expect(kgTypePath('acct1', t)).toBe(`/space/acct1/kg-types/${encodeURIComponent(t)}?mode=view`);
    expect(kgTypePath('acct1', t, 'urn:vitalgraph:acct1:kg_types')).toBe(`/space/acct1/kg-types/${encodeURIComponent(t)}?mode=view`);
  });
  it('opens a type in any other graph as a graph object', () => {
    expect(kgTypePath('acct1', t, 'urn:g:custom')).toBe(
      `/space/acct1/graph/${encodeURIComponent('urn:g:custom')}/objects/${encodeURIComponent(t)}?mode=view`);
  });
});
