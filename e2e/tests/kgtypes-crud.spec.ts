import { test, expect, request, type Page } from '@playwright/test';
import { ADMIN_USER, ADMIN_PASS } from '../seed-constants';
import { termValue } from '../nquads';

/**
 * Tier 7 — KG Types CRUD Write Operations
 *
 * Tests the Create, List, Update, and Delete flows for KG types.
 * KG Types use a fixed system space (sp_kg_types) with no graph requirement.
 */

const SP_KG_TYPES = 'sp_kg_types';
const CRUD_TYPE_NAME = 'E2E CRUD Test Type';
const UPDATED_TYPE_DESC = 'Updated by E2E CRUD test';
const HAS_NAME = 'http://vital.ai/ontology/vital-core#hasName';
const HAS_DESC = 'http://vital.ai/ontology/haley-ai-kg#hasKGraphDescription';

/** Delete any KG type with CRUD_TYPE_NAME via API (idempotent cleanup). */
async function cleanupCrudType() {
  const baseURL = process.env.VG_TEST_URL || 'http://localhost:8002';
  const ctx = await request.newContext({ baseURL });
  const loginResp = await ctx.post('/api/login', {
    form: { username: ADMIN_USER, password: ADMIN_PASS },
  });
  const { access_token } = await loginResp.json();
  const headers = { Authorization: `Bearer ${access_token}` };

  // Find our type by a keyword search on its name: the system space can hold
  // thousands of types (a loaded ontology), so the first page of the plain
  // list does not contain it and a page-scan cleanup left copies behind.
  const searchResp = await ctx.get('/api/graphs/kgtypes/search', {
    params: { space_id: SP_KG_TYPES, q: CRUD_TYPE_NAME, search_mode: 'keyword', page_size: 1000 },
    headers,
  });
  const found = ((await searchResp.json()).types || []) as Array<{ uri?: string; name?: string }>;
  const urisToDelete = new Set<string>(
    found.filter(t => t.uri && termValue(t.name ?? '') === CRUD_TYPE_NAME).map(t => t.uri as string));

  for (const uri of urisToDelete) {
    await ctx.delete('/api/graphs/kgtypes', {
      params: { space_id: SP_KG_TYPES, uri },
      headers,
    });
  }
  await ctx.dispose();
}

/**
 * The KG Types list, narrowed to our type by a keyword search. `sp_kg_types`
 * can hold thousands of types (a loaded ontology), so the type is not on the
 * first page of the unfiltered list; keyword search (SPARQL CONTAINS) needs no
 * index and finds it however large the space is.
 */
async function openTypeRow(page: Page) {
  await page.goto('/kg-types');
  await expect(page.locator('[data-testid="kgtypes-page"]')).toBeVisible({ timeout: 10_000 });
  const search = page.getByPlaceholder(/Search types/);
  await search.fill(CRUD_TYPE_NAME);
  await search.press('Enter');
  const row = page.locator('[data-testid="type-row"]', { hasText: CRUD_TYPE_NAME });
  await expect(row).toBeVisible({ timeout: 10_000 });
  return row;
}

test.describe('KG Types CRUD', () => {
  test.describe.configure({ mode: 'serial' });

  test.beforeAll(async () => { await cleanupCrudType(); });
  test.afterAll(async () => { await cleanupCrudType(); });

  test('create a new KG type via the UI', async ({ page }) => {
    await page.goto('/kg-types/new?mode=create');
    await expect(page.locator('[data-testid="kgtype-detail-page"]')).toBeVisible({ timeout: 10_000 });
    await expect(page.getByTestId('object-detail-title')).toHaveText('Create KG Type');

    // Add a hasName property via the "Add Property" form
    const detail = page.locator('[data-testid="object-detail"]');
    await detail.locator('#new-predicate').fill(HAS_NAME);
    await detail.locator('#new-value').fill(CRUD_TYPE_NAME);
    await detail.locator('button', { hasText: 'Add' }).click();

    // Click Create and assert the write actually happened.
    //
    // The old assertion was `toHaveURL(/\/kg-types/)`, which the CREATE page's
    // own URL (/kg-types/new?mode=create) already satisfies — so this test
    // passed even when no POST was ever issued, and the failure surfaced one
    // test later as "new type appears in the types list" finding an empty list.
    // See issues/022. Anchor the URL and wait on the response instead.
    const createPost = page.waitForResponse(
      (r) => r.url().includes('/api/graphs/kgtypes') && r.request().method() === 'POST',
      { timeout: 15_000 },
    );
    await page.locator('button', { hasText: 'Create' }).click();
    const createResp = await createPost;
    expect(createResp.status(), 'create POST should succeed').toBe(200);
    expect((await createResp.json()).success, 'create POST body should report success').toBeTruthy();

    // Should redirect back to the KG Types list (not stay on /kg-types/new)
    await expect(page).toHaveURL(/\/kg-types(\?|$)/, { timeout: 10_000 });
  });

  test('new type appears in the types list', async ({ page }) => {
    await openTypeRow(page);
  });

  test('update the type via the UI', async ({ page }) => {
    // Click the View button on the row with our type
    const typeRow = await openTypeRow(page);
    await typeRow.locator('button[title="View"]').click();

    // Wait for detail page
    await expect(page.locator('[data-testid="kgtype-detail-page"]')).toBeVisible({ timeout: 10_000 });
    await expect(page.getByTestId('object-detail-title')).toHaveText('KG Type Details');

    // Switch to edit mode
    await page.locator('button', { hasText: 'Edit' }).click();

    // Add a description property via the "Add Property" form
    const detail = page.locator('[data-testid="object-detail"]');
    await detail.locator('#new-predicate').fill(HAS_DESC);
    await detail.locator('#new-value').fill(UPDATED_TYPE_DESC);
    await detail.locator('button', { hasText: 'Add' }).click();

    // Click Save
    await page.locator('button', { hasText: 'Save' }).click();

    // Should switch back to view mode — verify the description appears in properties
    await expect(page.getByText(UPDATED_TYPE_DESC)).toBeVisible({ timeout: 10_000 });
  });

  test('delete the type via the UI', async ({ page }) => {
    // Click the Delete (trash) button on the row with our type
    const typeRow = await openTypeRow(page);
    await typeRow.locator('button[title="Delete"]').click();

    // Confirm modal
    const modal = page.locator('[role="dialog"]');
    await expect(modal).toBeVisible({ timeout: 5_000 });
    await expect(modal.getByText(/delete kg type/i)).toBeVisible();

    // Click Delete in the modal
    await modal.getByRole('button', { name: /delete/i }).first().click();

    // Type should be removed from the (still filtered) results
    await expect(
      page.locator('[data-testid="type-row"]', { hasText: CRUD_TYPE_NAME })
    ).not.toBeVisible({ timeout: 5_000 });
  });
});
