import { test, expect, request, type APIRequestContext, type Page } from '@playwright/test';
import { ADMIN_USER, ADMIN_PASS } from '../seed-constants';
import { createSpace, dropSpace } from './space-fixtures';

/**
 * KG Prototypes UI — list, search, detail, edit, delete, and the panel on a
 * KG type's page.
 *
 * Runs in `sp_kg_types`: it is the only space whose creation sets up the KG
 * type search the prototype search depends on, and the KG type page is fixed
 * to that space. Everything this suite writes lives under `urn:e2e:kgproto:`
 * and is removed before and after the run, so other suites writing to the
 * space are unaffected.
 *
 * Seeded through the API: four slot types, a frame type, an entity type, one
 * frame prototype (three slots, the first required and carrying an allowed
 * value the editor never shows) and one entity prototype linking the frame.
 */

const BASE_URL = process.env.VG_TEST_URL || 'http://localhost:8002';
const SPACE = 'sp_kg_types';
const GRAPH = 'urn:vitalgraph:sp_kg_types:kg_types';

const VC = 'http://vital.ai/ontology/vital-core#';
const KG = 'http://vital.ai/ontology/haley-ai-kg#';
const RDF_TYPE = 'http://www.w3.org/1999/02/22-rdf-syntax-ns#type';
const XSD = 'http://www.w3.org/2001/XMLSchema#';

const U = 'urn:e2e:kgproto:';
const FT = U + 'ft:courtship';
const ET = U + 'et:songbird';
const FP = U + 'fp:courtship';
const EP = U + 'ep:songbird';
const ST = {
  suitor: U + 'st:suitor',
  display: U + 'st:display',
  venue: U + 'st:venue',
  witness: U + 'st:witness',
};
const NAMES = {
  frame: 'E2E Proto Courtship',
  entity: 'E2E Proto Songbird',
  suitor: 'E2E Proto Suitor',
  display: 'E2E Proto Display',
  venue: 'E2E Proto Venue',
  witness: 'E2E Proto Witness',
};
const KEEP = 'e2e-keep-me';

type Quad = { s: string; p: string; o: string; g?: string };
const uri = (u: string) => `<${u}>`;
const str = (v: string) => `"${v}"^^<${XSD}string>`;
const int = (n: number) => `"${n}"^^<${XSD}integer>`;

/** The three triples every stored object carries, plus `props`. */
function obj(s: string, cls: string, props: Array<[string, string]>, g?: string): Quad[] {
  const q = (p: string, o: string): Quad => ({ s: uri(s), p: uri(p), o, ...(g ? { g: uri(g) } : {}) });
  return [q(RDF_TYPE, uri(cls)), q(VC + 'vitaltype', uri(cls)), q(VC + 'URIProp', uri(s)),
          ...props.map(([p, o]) => q(p, o))];
}

async function api(): Promise<{ ctx: APIRequestContext; headers: Record<string, string> }> {
  const ctx = await request.newContext({ baseURL: BASE_URL });
  const login = await ctx.post('/api/login', { form: { username: ADMIN_USER, password: ADMIN_PASS } });
  const { access_token } = await login.json();
  return { ctx, headers: { Authorization: `Bearer ${access_token}` } };
}

/** Remove everything this suite writes (idempotent: missing objects are a 200 not_found). */
async function cleanup() {
  const { ctx, headers } = await api();
  await ctx.delete('/api/graphs/kgprototypes/entity', { headers, params: { space_id: SPACE, graph_id: GRAPH, uri: EP } });
  await ctx.delete('/api/graphs/kgprototypes/frame',
                   { headers, params: { space_id: SPACE, graph_id: GRAPH, uri: FP, force: 'true' } });
  for (const t of [FT, ET, ...Object.values(ST)]) {
    await ctx.delete('/api/graphs/kgtypes', { headers, params: { space_id: SPACE, uri: t } });
  }
  await ctx.dispose();
}

async function seed() {
  const { ctx, headers } = await api();
  const types: Quad[] = [
    ...obj(FT, KG + 'KGFrameType', [[VC + 'hasName', str(NAMES.frame)]]),
    ...obj(ET, KG + 'KGEntityType', [[VC + 'hasName', str(NAMES.entity)]]),
    ...(['suitor', 'display', 'venue', 'witness'] as const).flatMap(k => obj(ST[k], KG + 'KGSlotType', [
      [VC + 'hasName', str(NAMES[k])],
      // Suitor carries allowed values, which only a choice / taxonomy slot may have
      [KG + 'hasKGSlotTypeClassURI',
       uri(KG + (k === 'suitor' ? 'KGChoiceSlot' : k === 'display' ? 'KGTextSlot' : 'KGEntitySlot'))],
    ])),
  ];
  const t = await ctx.post('/api/graphs/kgtypes', { headers, params: { space_id: SPACE }, data: { quads: types } });
  expect(t.ok(), await t.text()).toBeTruthy();

  const slot = (k: 'suitor' | 'display' | 'venue', seq: number, extra: Array<[string, string]> = []) => [
    ...obj(`${FP}:slot:${k}`, KG + 'KGSlotProtoType', [[KG + 'hasKGSlotType', uri(ST[k])]], GRAPH),
    ...obj(`${FP}:slot-edge:${k}`, KG + 'Edge_hasKGSlotProtoType', [
      [VC + 'hasEdgeSource', uri(FP)], [VC + 'hasEdgeDestination', uri(`${FP}:slot:${k}`)],
      [KG + 'hasKGSlotRoleSequence', int(seq)], [KG + 'hasKGMinCardinality', int(seq === 1 ? 1 : 0)],
      ...extra,
    ], GRAPH),
  ];
  const frame = [
    ...obj(FP, KG + 'KGFrameProtoType', [[KG + 'hasKGFrameType', uri(FT)]], GRAPH),
    ...slot('suitor', 1, [[KG + 'hasKGAllowedValues', str(KEEP)]]),
    ...slot('display', 2),
    ...slot('venue', 3),
  ];
  const f = await ctx.post('/api/graphs/kgprototypes/frame',
                           { headers, params: { space_id: SPACE, graph_id: GRAPH }, data: { quads: frame } });
  const fr = await f.json();
  expect(fr.status, `seed frame prototype: ${JSON.stringify(fr.errors ?? fr.message)}`).toBe('created');

  const entity = [
    ...obj(EP, KG + 'KGEntityProtoType', [[KG + 'hasKGEntityType', uri(ET)]], GRAPH),
    ...obj(`${EP}:frame-edge:courtship`, KG + 'Edge_hasKGFrameProtoType', [
      [VC + 'hasEdgeSource', uri(EP)], [VC + 'hasEdgeDestination', uri(FP)],
      [VC + 'hasListIndex', int(0)], [KG + 'hasKGMinCardinality', int(1)],
    ], GRAPH),
  ];
  const e = await ctx.post('/api/graphs/kgprototypes/entity',
                           { headers, params: { space_id: SPACE, graph_id: GRAPH }, data: { quads: entity } });
  const er = await e.json();
  expect(er.status, `seed entity prototype: ${JSON.stringify(er.errors ?? er.message)}`).toBe('created');
  await ctx.dispose();
}

const listPath = (kind: 'frame' | 'entity') => `/kg-prototypes?space_id=${SPACE}&kind=${kind}`;
const detailPath = (kind: 'frame' | 'entity', u: string) =>
  `/kg-prototypes/${kind}?${new URLSearchParams({ space_id: SPACE, uri: u })}`;

/** The list page, page size 100, the row for `typeName`. */
async function openList(page: Page, kind: 'frame' | 'entity', typeName: string) {
  await page.goto(listPath(kind));
  const pageEl = page.getByTestId('kg-prototypes-page');
  await expect(pageEl).toBeVisible({ timeout: 10_000 });
  await pageEl.locator('select').last().selectOption('100');
  const row = page.getByTestId('prototype-table').locator('tbody tr', { hasText: typeName });
  await expect(row).toBeVisible({ timeout: 10_000 });
  return row;
}

const slotTypeCells = (page: Page) => page.getByTestId('slot-table').locator('tbody tr td:nth-child(2)');
const editorRows = (page: Page) => page.getByTestId('slot-editor').locator('div:has(> button[title="Up"])');

async function saveFrame(page: Page) {
  const resp = page.waitForResponse(r => r.url().includes('/api/graphs/kgprototypes/frame')
                                        && r.request().method() === 'POST');
  await page.getByRole('button', { name: 'Save' }).click();
  return (await (await resp).json()) as { status: string; added_count: number; removed_count: number };
}

test.describe('KG Prototypes UI', () => {
  // Seeding creates types (and, below, a space): allow for a cold server.
  test.describe.configure({ mode: 'serial', timeout: 120_000 });

  test.beforeAll(async () => {
    await cleanup();
    await seed();
  });

  test.afterAll(async () => {
    await cleanup();
  });

  test('list page shows the frame and entity prototypes in their tabs', async ({ page }) => {
    const frameRow = await openList(page, 'frame', NAMES.frame);
    // Slots, Required
    await expect(frameRow.locator('td').nth(2)).toHaveText('3');
    await expect(frameRow.locator('td').nth(3)).toHaveText('1');

    await page.getByRole('button', { name: 'Entity Prototypes' }).click();
    await expect(page).toHaveURL(/kind=entity/);
    const entityRow = page.getByTestId('prototype-table').locator('tbody tr', { hasText: NAMES.entity });
    await expect(entityRow).toBeVisible({ timeout: 10_000 });
    await expect(entityRow.locator('td').nth(2)).toHaveText('1');
    // The frame prototype is not listed on the entity tab
    await expect(page.getByTestId('prototype-table').locator('tbody tr', { hasText: NAMES.frame })).toHaveCount(0);
  });

  test('search finds a frame prototype by its type name', async ({ page }) => {
    await page.goto(listPath('frame'));
    const pageEl = page.getByTestId('kg-prototypes-page');
    await expect(pageEl).toBeVisible({ timeout: 10_000 });
    await pageEl.getByPlaceholder(/Search frame prototypes/).fill('Courtship');
    await pageEl.locator('select').first().selectOption('fts');

    // The type's text index is filled by the index-sync worker, not in the
    // write's transaction: retry the search until the hit shows up.
    const hit = page.getByTestId('prototype-table').locator('tbody tr', { hasText: NAMES.frame });
    await expect(async () => {
      const resp = page.waitForResponse(r => r.url().includes('/api/graphs/kgprototypes/search'));
      await pageEl.getByPlaceholder(/Search frame prototypes/).press('Enter');
      expect((await (await resp).json()).status).not.toBe('query_failed');
      await expect(hit).toBeVisible({ timeout: 2_000 });
    }).toPass({ timeout: 45_000, intervals: [1_000, 2_000, 5_000] });
    await expect(page.getByTestId('prototype-table').locator('thead')).toContainText('Score');

    // Clear returns to the full list
    await page.getByRole('button', { name: 'Clear' }).click();
    await expect(page.getByTestId('prototype-table').locator('thead')).not.toContainText('Score');
  });

  test('frame detail shows the slots in order with cardinality and constraints', async ({ page }) => {
    const row = await openList(page, 'frame', NAMES.frame);
    await row.locator('button[title="View"]').click();
    await expect(page.getByTestId('kg-prototype-detail')).toBeVisible({ timeout: 10_000 });
    await expect(page).toHaveURL(/\/kg-prototypes\/frame\?/);

    await expect(slotTypeCells(page)).toHaveText([
      new RegExp(`${NAMES.suitor}.*required`), new RegExp(NAMES.display), new RegExp(NAMES.venue),
    ]);
    const first = page.getByTestId('slot-table').locator('tbody tr').first();
    await expect(first.locator('td').nth(3)).toHaveText('1..∗');
    await expect(first.locator('td').nth(5)).toContainText(`values: ${KEEP}`);
  });

  test('editing reorders slots and sets a max; properties the editor does not show survive', async ({ page }) => {
    await page.goto(detailPath('frame', FP));
    await expect(page.getByTestId('slot-table')).toBeVisible({ timeout: 10_000 });

    await page.getByRole('button', { name: 'Edit' }).click();
    await expect(page.getByTestId('slot-editor')).toBeVisible();
    await expect(editorRows(page)).toHaveCount(3);

    // Move Suitor down below Display, then give Suitor (now 2nd) a max of 3
    await editorRows(page).nth(0).locator('button[title="Down"]').click();
    await expect(editorRows(page).nth(0)).toContainText('display');
    await editorRows(page).nth(1).locator('input[type="number"]').nth(1).fill('3');

    const r = await saveFrame(page);
    expect(r.status).toBe('updated');
    await expect(page.getByRole('alert').filter({ hasText: 'Saved (' })).toBeVisible();

    // Read back from the server (the page reloads after save) — and again after a full reload
    for (const reload of [false, true]) {
      if (reload) await page.reload();
      await expect(slotTypeCells(page)).toHaveText([
        new RegExp(NAMES.display), new RegExp(NAMES.suitor), new RegExp(NAMES.venue),
      ], { timeout: 10_000 });
      const suitor = page.getByTestId('slot-table').locator('tbody tr').nth(1);
      await expect(suitor.locator('td').nth(0)).toHaveText('2');
      await expect(suitor.locator('td').nth(3)).toHaveText('1..3');
      await expect(suitor.locator('td').nth(5)).toContainText(`values: ${KEEP}`);
    }
  });

  test('saving without changes is a no-op', async ({ page }) => {
    await page.goto(detailPath('frame', FP));
    await expect(page.getByTestId('slot-table')).toBeVisible({ timeout: 10_000 });
    await page.getByRole('button', { name: 'Edit' }).click();
    const r = await saveFrame(page);
    expect(r.status).toBe('no_op');
    await expect(page.getByRole('alert').filter({ hasText: 'No changes.' })).toBeVisible();
  });

  test('adding and then removing a slot', async ({ page }) => {
    await page.goto(detailPath('frame', FP));
    await expect(page.getByTestId('slot-table')).toBeVisible({ timeout: 10_000 });

    await page.getByRole('button', { name: 'Edit' }).click();
    await page.getByPlaceholder('Slot type URI to add').fill(ST.witness);
    await page.getByRole('button', { name: 'Add slot' }).click();
    await expect(editorRows(page)).toHaveCount(4);
    await expect(editorRows(page).nth(3)).toContainText('(new)');
    expect((await saveFrame(page)).status).toBe('updated');
    await expect(slotTypeCells(page)).toHaveText([
      new RegExp(NAMES.display), new RegExp(NAMES.suitor), new RegExp(NAMES.venue), new RegExp(NAMES.witness),
    ], { timeout: 10_000 });

    await page.getByRole('button', { name: 'Edit' }).click();
    await editorRows(page).nth(3).locator('button[title="Remove"]').click();
    await expect(editorRows(page)).toHaveCount(3);
    expect((await saveFrame(page)).status).toBe('updated');
    await expect(slotTypeCells(page)).toHaveText([
      new RegExp(NAMES.display), new RegExp(NAMES.suitor), new RegExp(NAMES.venue),
    ], { timeout: 10_000 });
  });

  test('entity detail lists its frame and links to the frame prototype', async ({ page }) => {
    await page.goto(detailPath('entity', EP));
    const table = page.getByTestId('frame-table');
    await expect(table).toBeVisible({ timeout: 10_000 });
    const rows = table.locator('tbody tr');
    await expect(rows).toHaveCount(1);
    await expect(rows.first()).toContainText(NAMES.frame);
    await expect(rows.first().locator('td').nth(2)).toHaveText('1..∗');
    await expect(rows.first().locator('td').nth(3)).toHaveText('3');

    await rows.first().getByRole('link', { name: /frame prototype/ }).click();
    await expect(page).toHaveURL(/\/kg-prototypes\/frame\?/);
    await expect(page.getByTestId('slot-table')).toBeVisible({ timeout: 10_000 });
  });

  test('a KG type page lists its prototypes', async ({ page }) => {
    await page.goto(`/kg-types/${encodeURIComponent(FT)}?mode=view`);
    const panel = page.getByTestId('type-prototypes-panel');
    await expect(panel).toBeVisible({ timeout: 15_000 });
    await expect(panel).toContainText('Prototypes (scenarios)');
    await expect(panel).toContainText('3 slots, 1 required');

    // A slot type's page lists the frame prototypes that use it
    await page.goto(`/kg-types/${encodeURIComponent(ST.venue)}?mode=view`);
    const slotPanel = page.getByTestId('type-prototypes-panel');
    await expect(slotPanel).toContainText('Used in frame prototypes', { timeout: 15_000 });
    await expect(slotPanel.getByRole('link')).toHaveCount(1);

    await slotPanel.getByRole('link').click();
    await expect(page).toHaveURL(/\/kg-prototypes\/frame\?/);
    await expect(page.getByTestId('kg-prototype-detail')).toContainText(FP);
  });

  test('deleting a frame prototype in use asks again, then unlinks and deletes', async ({ page }) => {
    const row = await openList(page, 'frame', NAMES.frame);
    await row.locator('button[title="Delete"]').click();
    const dialog = page.getByRole('dialog');
    await expect(dialog).toContainText('Delete frame prototype');

    const first = page.waitForResponse(r => r.url().includes('/api/graphs/kgprototypes/frame')
                                         && r.request().method() === 'DELETE');
    await dialog.getByRole('button', { name: 'Delete' }).click();
    const r1 = await (await first).json();
    expect(r1.status).toBe('invalid_request');
    expect(r1.referenced_by).toEqual([EP]);
    await expect(dialog).toContainText('Frame prototype in use');
    await expect(dialog).toContainText('Used by 1 entity prototype(s)');

    const second = page.waitForResponse(r => r.url().includes('/api/graphs/kgprototypes/frame')
                                          && r.request().method() === 'DELETE');
    await dialog.getByRole('button', { name: 'Unlink and delete' }).click();
    expect((await (await second).json()).status).toBe('deleted');
    await expect(dialog).toBeHidden();
    await expect(page.getByTestId('prototype-table').locator('tbody tr', { hasText: NAMES.frame })).toHaveCount(0);

    // The entity prototype is kept, without the link
    const entityRow = await openList(page, 'entity', NAMES.entity);
    await expect(entityRow.locator('td').nth(2)).toHaveText('0');
  });

  test('deleting an entity prototype', async ({ page }) => {
    const row = await openList(page, 'entity', NAMES.entity);
    await row.locator('button[title="Delete"]').click();
    const dialog = page.getByRole('dialog');
    await expect(dialog).toContainText('Its frame prototypes are kept.');
    const resp = page.waitForResponse(r => r.url().includes('/api/graphs/kgprototypes/entity')
                                        && r.request().method() === 'DELETE');
    await dialog.getByRole('button', { name: 'Delete' }).click();
    expect((await (await resp).json()).status).toBe('deleted');
    await expect(page.getByTestId('prototype-table').locator('tbody tr', { hasText: NAMES.entity })).toHaveCount(0);
  });
});

/**
 * Prototypes in an ordinary space (not `sp_kg_types`): the space has no KG type
 * search index unless one is set up, so search matches type names and says so;
 * type links open the type in that space — on the space's KG type page for its
 * types graph, as a graph object for any other graph.
 */
test.describe('KG Prototypes UI in an ordinary space', () => {
  // Seeding creates types (and, below, a space): allow for a cold server.
  test.describe.configure({ mode: 'serial', timeout: 120_000 });

  const ACCT = 'e2e_kgproto_acct';
  const TYPES_G = `urn:vitalgraph:${ACCT}:kg_types`;
  const CUSTOM_G = U + 'custom';
  const A = {
    ft: U + 'acct:ft:greeting', st: U + 'acct:st:greeter', fp: U + 'acct:fp:greeting',
    cft: U + 'acct:ft:farewell', cst: U + 'acct:st:leaver', cfp: U + 'acct:fp:farewell',
  };
  const A_NAMES = { ft: 'E2E Acct Greeting', st: 'E2E Acct Greeter', cft: 'E2E Acct Farewell', cst: 'E2E Acct Leaver' };

  const frameProto = (fp: string, ft: string, st: string, g: string) => [
    ...obj(fp, KG + 'KGFrameProtoType', [[KG + 'hasKGFrameType', uri(ft)]], g),
    ...obj(`${fp}:slot:a`, KG + 'KGSlotProtoType', [[KG + 'hasKGSlotType', uri(st)]], g),
    ...obj(`${fp}:slot-edge:a`, KG + 'Edge_hasKGSlotProtoType', [
      [VC + 'hasEdgeSource', uri(fp)], [VC + 'hasEdgeDestination', uri(`${fp}:slot:a`)],
      [KG + 'hasKGSlotRoleSequence', int(1)], [KG + 'hasKGMinCardinality', int(1)],
    ], g),
  ];
  const types = (ft: string, ftName: string, st: string, stName: string, g?: string) => [
    ...obj(ft, KG + 'KGFrameType', [[VC + 'hasName', str(ftName)]], g),
    ...obj(st, KG + 'KGSlotType', [[VC + 'hasName', str(stName)],
                                   [KG + 'hasKGSlotTypeClassURI', uri(KG + 'KGEntitySlot')]], g),
  ];

  test.beforeAll(async () => {
    await createSpace(ACCT, TYPES_G, { description: 'E2E prototypes in an ordinary space' });
    const { ctx, headers } = await api();
    const g = await ctx.put('/api/graphs/graph', { headers, params: { space_id: ACCT, graph_uri: CUSTOM_G } });
    expect(g.ok(), await g.text()).toBeTruthy();

    // The space's types graph: types through /kgtypes, a prototype on them
    const t = await ctx.post('/api/graphs/kgtypes', { headers, params: { space_id: ACCT },
                                                      data: { quads: types(A.ft, A_NAMES.ft, A.st, A_NAMES.st) } });
    expect(t.ok(), await t.text()).toBeTruthy();
    const f = await (await ctx.post('/api/graphs/kgprototypes/frame', { headers, params: { space_id: ACCT },
      data: { quads: frameProto(A.fp, A.ft, A.st, TYPES_G) } })).json();
    expect(f.status, JSON.stringify(f.errors ?? f.message)).toBe('created');

    // A custom graph: types through /objects, a prototype on them
    const o = await ctx.post('/api/graphs/objects', { headers, params: { space_id: ACCT, graph_id: CUSTOM_G },
      data: { quads: types(A.cft, A_NAMES.cft, A.cst, A_NAMES.cst, CUSTOM_G) } });
    expect(o.ok(), await o.text()).toBeTruthy();
    const cf = await (await ctx.post('/api/graphs/kgprototypes/frame', { headers,
      params: { space_id: ACCT, graph_id: CUSTOM_G }, data: { quads: frameProto(A.cfp, A.cft, A.cst, CUSTOM_G) } })).json();
    expect(cf.status, JSON.stringify(cf.errors ?? cf.message)).toBe('created');
    await ctx.dispose();
  });

  test.afterAll(async () => {
    await dropSpace(ACCT);
  });

  test('search without a type index matches type names and says so', async ({ page }) => {
    await page.goto(`/kg-prototypes?space_id=${ACCT}&kind=frame`);
    const pageEl = page.getByTestId('kg-prototypes-page');
    await expect(page.getByTestId('prototype-table')).toBeVisible({ timeout: 10_000 });

    const resp = page.waitForResponse(r => r.url().includes('/api/graphs/kgprototypes/search'));
    await pageEl.getByPlaceholder(/Search frame prototypes/).fill('acct greeting');
    await pageEl.getByPlaceholder(/Search frame prototypes/).press('Enter');
    const body = await (await resp).json();
    expect(body.status).toBe('found');
    expect(body.mode).toBe('name');

    await expect(page.getByTestId('search-note')).toContainText('no KG type search index');
    const rows = page.getByTestId('prototype-table').locator('tbody tr');
    await expect(rows).toHaveCount(1);
    await expect(rows.first()).toContainText(A_NAMES.ft);
    await expect(page.getByTestId('prototype-table').locator('thead')).not.toContainText('Score');

    await page.getByRole('button', { name: 'Clear' }).click();
    await expect(page.getByTestId('search-note')).toHaveCount(0);
  });

  test("type links open the type in the prototype's space", async ({ page }) => {
    await page.goto(`/kg-prototypes/frame?${new URLSearchParams({ space_id: ACCT, uri: A.fp })}`);
    await expect(page.getByTestId('slot-table')).toBeVisible({ timeout: 10_000 });

    await page.getByTestId('kg-prototype-detail').getByRole('link', { name: A_NAMES.ft }).click();
    await expect(page).toHaveURL(new RegExp(`/space/${ACCT}/kg-types/${encodeURIComponent(A.ft)}`));
    await expect(page.getByTestId('kgtype-detail-page')).toBeVisible({ timeout: 10_000 });
    await expect(page.getByTestId('object-detail')).toContainText(A.ft, { timeout: 10_000 });
    // ... and that page's panel finds the prototype in the same space
    const panel = page.getByTestId('type-prototypes-panel');
    await expect(panel).toContainText('1 slots, 1 required', { timeout: 10_000 });
  });

  test('type links in a custom graph open the type as a graph object', async ({ page }) => {
    await page.goto(`/kg-prototypes/frame?${new URLSearchParams({ space_id: ACCT, graph_id: CUSTOM_G, uri: A.cfp })}`);
    await expect(page.getByTestId('slot-table')).toBeVisible({ timeout: 10_000 });

    await page.getByTestId('slot-table').getByRole('link', { name: A_NAMES.cst }).click();
    await expect(page).toHaveURL(new RegExp(
      `/space/${ACCT}/graph/${encodeURIComponent(CUSTOM_G)}/objects/${encodeURIComponent(A.cst)}`));
    await expect(page.getByTestId('object-detail')).toContainText(A.cst, { timeout: 10_000 });
  });

  test("the KG Types page lists this space's types and stays in the space", async ({ page }) => {
    await page.goto(`/space/${ACCT}/kg-types`);
    await expect(page.getByTestId('kgtypes-page')).toBeVisible({ timeout: 10_000 });
    await expect(page.getByTestId('kgtypes-space-note')).toContainText(TYPES_G);
    const row = page.locator('[data-testid="type-row"]', { hasText: A_NAMES.ft });
    await expect(row).toBeVisible({ timeout: 10_000 });
    // Only this space's types graph: the custom graph's types are not listed
    await expect(page.locator('[data-testid="type-row"]', { hasText: A_NAMES.cft })).toHaveCount(0);

    await row.locator('button[title="View"]').click();
    await expect(page).toHaveURL(new RegExp(`/space/${ACCT}/kg-types/${encodeURIComponent(A.ft)}`));
    await expect(page.getByTestId('object-detail')).toContainText(A.ft, { timeout: 10_000 });
    await page.getByRole('button', { name: /back/i }).first().click();
    await expect(page).toHaveURL(new RegExp(`/space/${ACCT}/kg-types$`));
  });

  test('type search can be set up from the KG Types page', async ({ page }) => {
    await page.goto(`/space/${ACCT}/kg-types`);
    const setup = page.getByTestId('kgtypes-setup-search');
    await expect(setup).toBeVisible({ timeout: 10_000 });
    const resp = page.waitForResponse(r => r.url().includes('/api/graphs/kgtypes/search-setup')
                                        && r.request().method() === 'POST');
    await setup.click();
    expect((await (await resp).json()).status).toBe('created');
    await expect(setup).toHaveCount(0, { timeout: 10_000 });

    // Full-text search now finds the space's type (the worker indexes it)
    const search = page.getByPlaceholder(/Search types/);
    await page.locator('select').filter({ hasText: 'Full-text' }).selectOption('fts');
    await expect(async () => {
      await search.fill('greeting');
      await search.press('Enter');
      await expect(page.locator('[data-testid="type-row"]', { hasText: A_NAMES.ft })).toBeVisible({ timeout: 2_000 });
    }).toPass({ timeout: 30_000, intervals: [1_000, 2_000] });
  });
});
