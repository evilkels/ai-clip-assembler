import { expect, test, type Locator, type Page, type Route } from '@playwright/test';
import { fixtureVideo, setupReview } from './reviewSetup';

test.describe.configure({ timeout: 180_000 });

test.afterEach(async ({ page }) => {
  // Let in-flight route.fetch handlers finish before Playwright tears down the page.
  await page.unrouteAll({ behavior: 'wait' });
});

const FIND_MORE = '**/projects/*/clips/find-more';

interface FindMoreBody {
  clips: Array<Record<string, unknown> & { clip_id: string; file_id: string; overall_score: number }>;
  added_clip_ids: string[];
  added_count: number;
}

async function setupFindMore(page: Page): Promise<{ documentUrl: string }> {
  const analyze = page.waitForRequest('**/projects/*/analyze');
  await setupReview(page, {
    videos: [
      fixtureVideo('find-more-a', 'slateblue', 12),
      fixtureVideo('find-more-b', 'seagreen', 8),
    ],
  });
  return { documentUrl: (await analyze).url().replace(/\/analyze$/, '/timeline/document') };
}

function sourceRow(page: Page, fileName: string): Locator {
  return page.getByTestId('source-video-strip').getByRole('listitem').filter({ hasText: fileName });
}

async function chooseFindMore(row: Locator, choice: 'More clips' | 'Longer clips'): Promise<void> {
  await row.getByRole('button', { name: 'Find more' }).click();
  await row.getByRole('menuitem', { name: choice }).click();
}

/** Holds every Find more request until the test releases it. */
async function holdFindMore(page: Page): Promise<Route[]> {
  const held: Route[] = [];
  await page.route(FIND_MORE, (route) => {
    held.push(route);
  });
  return held;
}

async function fulfilFindMore(route: Route, change: (body: FindMoreBody) => void): Promise<void> {
  const response = await route.fetch();
  const body = (await response.json()) as FindMoreBody;
  change(body);
  await route.fulfill({ response, json: body });
}

function nothingAdded(body: FindMoreBody): void {
  body.added_clip_ids = [];
  body.added_count = 0;
}

test('More clips appends cards and keeps the Timeline', async ({ page }) => {
  const { documentUrl } = await setupFindMore(page);
  const cards = page.locator('.clip-card');
  const first = cards.first();
  const remove = first.getByRole('button', { name: 'Remove from working timeline' });
  // Analysis drafts a Timeline, so take the clip out before adding it by hand.
  if (await remove.isVisible()) await remove.click();
  await first.getByRole('button', { name: 'Add to working timeline' }).click();
  await expect(remove).toBeVisible();
  const itemCount = async () =>
    ((await (await page.request.get(documentUrl)).json()) as { document: { items: unknown[] } })
      .document.items.length;
  const itemsBefore = await itemCount();
  const cardsBefore = await cards.count();

  await expect(sourceRow(page, 'find-more-a.mp4')).toContainText('1 clip');
  const held = await holdFindMore(page);
  const row = sourceRow(page, 'find-more-a.mp4');
  await chooseFindMore(row, 'More clips');

  await expect(row.getByRole('button', { name: 'Finding…' })).toBeDisabled();
  await expect.poll(() => held.length).toBe(1);
  const request = held[0].request().postDataJSON() as { file_id: string; mode: string };
  expect(request).toEqual({ file_id: expect.any(String), mode: 'more' });
  await fulfilFindMore(held[0], (body) => {
    if (body.added_count > 0) return;
    const base = body.clips.find((clip) => clip.file_id === request.file_id)!;
    body.clips.push({
      ...base,
      clip_id: 'find-more-synthetic',
      start_sec: 9,
      end_sec: 12,
      duration_sec: 3,
      overall_score: base.overall_score - 1,
    });
    body.added_clip_ids = ['find-more-synthetic'];
    body.added_count = 1;
  });

  await expect(page.getByTestId('source-video-strip').getByRole('status')).toHaveText(
    'Added 1 clip from find-more-a.mp4',
  );
  await expect(row).toContainText('2 clips');
  await expect(cards).toHaveCount(cardsBefore + 1);
  const added = page.locator('.clip-card[data-new="true"]');
  await expect(added).toHaveCount(1);
  await expect(added.getByText('New', { exact: true })).toBeVisible();
  await expect(remove).toBeVisible();
  expect(await itemCount()).toBe(itemsBefore);
});

test('Longer clips with nothing to add says so', async ({ page }) => {
  await setupFindMore(page);
  await page.route(FIND_MORE, (route) => fulfilFindMore(route, nothingAdded));
  const row = sourceRow(page, 'find-more-a.mp4');
  const button = row.getByRole('button', { name: 'Find more' });
  const status = page.getByTestId('source-video-strip').getByRole('status');

  await button.click();
  await expect(button).toHaveAttribute('aria-expanded', 'true');
  await page.keyboard.press('Escape');
  await expect(row.getByRole('menu')).toHaveCount(0);
  await expect(button).toBeFocused();
  await button.click();
  await page.getByRole('heading', { name: 'Your clips' }).click();
  await expect(row.getByRole('menu')).toHaveCount(0);

  await chooseFindMore(row, 'Longer clips');

  await expect(status).toHaveText('No longer steady stretches in find-more-a.mp4 — try More clips');
  await expect(button).toBeEnabled();
  await expect(button).toBeFocused();

  await chooseFindMore(row, 'More clips');
  await expect(status).toHaveText('No more clips found in find-more-a.mp4');

  await page.unroute(FIND_MORE);
  await page.route(FIND_MORE, (route) =>
    route.fulfill({ status: 422, json: { detail: 'Analyze this video first' } }),
  );
  await chooseFindMore(row, 'More clips');
  await expect(status).toHaveText('Analyze this video first');

  await page.unroute(FIND_MORE);
  await page.route(FIND_MORE, (route) =>
    route.fulfill({ status: 409, json: { detail: 'Analysis already in progress for this project' } }),
  );
  await chooseFindMore(row, 'More clips');
  await expect(status).toHaveText('Analysis already in progress for this project');
});

test('Two rows can find more at once', async ({ page }) => {
  await setupFindMore(page);
  const held = await holdFindMore(page);
  const first = sourceRow(page, 'find-more-a.mp4');
  const second = sourceRow(page, 'find-more-b.mp4');

  await chooseFindMore(first, 'More clips');
  await chooseFindMore(second, 'More clips');
  await expect.poll(() => held.length).toBe(2);
  await fulfilFindMore(held[1], nothingAdded);

  await expect(second.getByRole('button', { name: 'Find more' })).toBeEnabled();
  await expect(first.getByRole('button', { name: 'Finding…' })).toBeDisabled();

  await fulfilFindMore(held[0], nothingAdded);
  await expect(first.getByRole('button', { name: 'Find more' })).toBeEnabled();
});
