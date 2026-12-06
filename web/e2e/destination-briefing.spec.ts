import {
  type Browser,
  expect,
  type Locator,
  type Page,
  type Response as PageResponse,
  type Route,
  test,
} from '@playwright/test';
import { asUser, signIn } from './support/auth';
import { requireCreds, SIGN_IN_TIMEOUT_MS } from './support/env';
import { latestCard, messageBox, optionGroup, pillButton } from './support/locators';

const API_TIMEOUT_MS = 30_000;
const UI_TIMEOUT_MS = 15_000;
const TEST_TIMEOUT_MS = 2 * SIGN_IN_TIMEOUT_MS + 180_000;
const ME_PATH = '/api/users/me';
const MESSAGES_PATH = /^\/api\/conversations\/[0-9a-f-]{36}\/messages$/i;
const CARD_ID = 'db-card-1';
const MAP_NOTICE = 'The map is unavailable right now.';
const SAVED_NOTE = 'Profile saved.';
const OWN_CITY = 'Hanoi';
const OTHER_CITY = 'Paris';
const CHECK_SOURCES = /check official sources/i;

const PROFILE_KEYS = ['nationality', 'secondPassport', 'homeCity', 'language'] as const;

type ProfileKey = (typeof PROFILE_KEYS)[number];
type ProfileValues = Record<ProfileKey, string | null>;
type Frame = [string, unknown];

const FIELD_LABELS: Record<ProfileKey, string> = {
  nationality: 'Nationality',
  secondPassport: 'Second passport',
  homeCity: 'Home city or airport',
  language: 'Preferred language',
};

const EMPTY_PROFILE: ProfileValues = {
  nationality: null,
  secondPassport: null,
  homeCity: null,
  language: null,
};

const FILLED_PROFILE: ProfileValues = {
  nationality: 'Vietnamese',
  secondPassport: 'French',
  homeCity: OWN_CITY,
  language: 'Vietnamese',
};

const NATIONALITY_AND_CITY: ProfileValues = {
  nationality: 'Vietnamese',
  secondPassport: null,
  homeCity: OWN_CITY,
  language: null,
};

const OTHER_PROFILE: ProfileValues = {
  nationality: 'French',
  secondPassport: null,
  homeCity: OTHER_CITY,
  language: 'French',
};

const VISA_LINK = { title: 'Japan visa requirements', url: 'https://visa.example/japan' };

const ADVISORY_LINK = {
  title: 'Japan travel advisory',
  url: 'https://advisory.example/japan',
};

const EASIER_PASSPORT_BRIEFING: Record<string, unknown> = {
  visa: {
    passport: 'French',
    need: 'none',
    summary: 'No visa is needed for a short tourist stay.',
    links: [VISA_LINK],
  },
  needsNationality: false,
  advisory: {
    issuer: 'Ministry of Foreign Affairs',
    summary: 'Exercise normal caution.',
    links: [ADVISORY_LINK],
  },
  events: [],
};

const FOOD_FAIR = {
  name: 'Tokyo Food Fair',
  date: '2027-03-10',
  place: 'Ueno Park',
  url: 'https://events.example/food-fair',
};

const EVENTS_BRIEFING: Record<string, unknown> = {
  visa: null,
  needsNationality: false,
  advisory: null,
  events: [FOOD_FAIR],
};

const NATIONALITY_BRIEFING: Record<string, unknown> = {
  visa: null,
  needsNationality: true,
  advisory: null,
  events: [],
};

const PILLS = [
  { text: 'Approve', action: 'approve' },
  { text: 'Reject', action: 'reject' },
];

const FOLLOW_UP: Frame[] = [
  ['token', { text: 'Noted.' }],
  ['done', {}],
];

const profileDialog = (page: Page): Locator => page.getByRole('dialog');
const profileField = (page: Page, key: ProfileKey): Locator =>
  profileDialog(page).getByLabel(FIELD_LABELS[key], { exact: true });
const briefingOf = (card: Locator): Locator =>
  card.getByRole('region', { name: 'Destination briefing' });

const isProfileWrite = (response: PageResponse): boolean =>
  response.request().method() === 'PUT' && new URL(response.url()).pathname === ME_PATH;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

function uniqueTag(): string {
  return `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 5)}`;
}

function fieldOf(body: Record<string, unknown>, key: string): string | null {
  const value = body[key];
  return typeof value === 'string' ? value : null;
}

function parseProfile(user: unknown): ProfileValues {
  const body = isRecord(user) ? user.profile : undefined;
  if (!isRecord(body)) {
    throw new Error('Unexpected profile body');
  }
  return {
    nationality: fieldOf(body, 'nationality'),
    secondPassport: fieldOf(body, 'secondPassport'),
    homeCity: fieldOf(body, 'homeCity'),
    language: fieldOf(body, 'language'),
  };
}

async function putProfile(page: Page, profile: ProfileValues): Promise<void> {
  const response = await page.request.put(ME_PATH, {
    data: profile,
    timeout: API_TIMEOUT_MS,
  });
  expect(response.status()).toBe(200);
}

async function readProfile(page: Page): Promise<ProfileValues> {
  const response = await page.request.get(ME_PATH, { timeout: API_TIMEOUT_MS });
  expect(response.status()).toBe(200);
  return parseProfile(await response.json());
}

async function readUserId(page: Page): Promise<string> {
  const response = await page.request.get('/api/users/me', { timeout: API_TIMEOUT_MS });
  expect(response.status()).toBe(200);
  const body: unknown = await response.json();
  if (!isRecord(body) || typeof body.id !== 'string') {
    throw new Error('The signed-in user has no id');
  }
  return body.id;
}

async function restoreProfile(page: Page): Promise<void> {
  try {
    await putProfile(page, EMPTY_PROFILE);
  } catch {
    return;
  }
}

async function withUserA(browser: Browser, run: (page: Page) => Promise<void>): Promise<void> {
  await asUser(browser, requireCreds('E2E_USER_A'), async (page) => {
    await putProfile(page, EMPTY_PROFILE);
    try {
      await run(page);
    } finally {
      await restoreProfile(page);
    }
  });
}

async function openProfile(page: Page): Promise<void> {
  await page.getByRole('button', { name: 'Profile', exact: true }).click();
  await expect(profileDialog(page)).toBeVisible({ timeout: UI_TIMEOUT_MS });
  await expect(profileField(page, 'nationality')).toBeEnabled({ timeout: UI_TIMEOUT_MS });
}

async function closeProfile(page: Page): Promise<void> {
  await profileDialog(page).getByRole('button', { name: 'Close', exact: true }).click();
  await expect(profileDialog(page)).toBeHidden({ timeout: UI_TIMEOUT_MS });
}

async function fillProfile(page: Page, values: ProfileValues): Promise<void> {
  for (const key of PROFILE_KEYS) {
    await profileField(page, key).fill(values[key] ?? '');
  }
}

async function expectProfileShown(page: Page, values: ProfileValues): Promise<void> {
  for (const key of PROFILE_KEYS) {
    const field = profileField(page, key);
    await expect(field).toHaveValue(values[key] ?? '', { timeout: UI_TIMEOUT_MS });
  }
}

async function saveProfile(page: Page): Promise<void> {
  const written = page.waitForResponse(isProfileWrite, { timeout: API_TIMEOUT_MS });
  await profileDialog(page).getByRole('button', { name: 'Save', exact: true }).click();
  expect((await written).status()).toBe(200);
  await expect(profileDialog(page).getByText(SAVED_NOTE)).toBeVisible({ timeout: UI_TIMEOUT_MS });
}

function sseFrame([event, data]: Frame): string {
  return `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
}

function sse(frames: Frame[]): string {
  return frames.map(sseFrame).join('');
}

function stubCard(): Record<string, unknown> {
  return {
    id: CARD_ID,
    status: 'open',
    flights: [
      {
        id: 'f1',
        summary: 'Flight one',
        priceUsd: 500,
        deepLink: 'https://flight.example/f1',
        legs: [],
        location: null,
      },
    ],
    hotels: [
      {
        id: 'h1',
        summary: 'Hotel one',
        priceUsd: 300,
        deepLink: 'https://hotel.example/h1',
        legs: [],
        location: { lat: 35.68, lon: 139.76 },
      },
    ],
    picked: { flightId: 'f1', hotelId: 'h1' },
    days: [
      {
        date: '2027-03-10',
        activities: ['Senso-ji'],
        weather: 'Mild',
        costUsd: 90,
        stops: [{ name: 'Senso-ji', lat: 35.71, lon: 139.79 }],
      },
    ],
    budget: {
      flightUsd: 500,
      hotelUsd: 300,
      dailyUsd: 90,
      totalUsd: 890,
      budgetUsd: null,
      overBudget: false,
    },
    reviewPins: [],
  };
}

function planTurn(briefing: Record<string, unknown> | null): Frame[] {
  const frames: Frame[] = [
    ['token', { text: 'Here is your plan.' }],
    ['plan_card', stubCard()],
  ];
  if (briefing !== null) {
    frames.push(['briefing', { cardId: CARD_ID, briefing }]);
  }
  frames.push(['pills', { items: PILLS }], ['done', {}]);
  return frames;
}

async function stubTurns(page: Page, turns: Frame[][], sent: unknown[]): Promise<void> {
  await page.route(
    (url) => MESSAGES_PATH.test(url.pathname),
    async (route: Route) => {
      const request = route.request();
      if (request.method() !== 'POST') {
        await route.fallback();
        return;
      }
      sent.push(request.postDataJSON());
      const body = sse(turns[sent.length - 1] ?? FOLLOW_UP);
      await route.fulfill({ status: 200, contentType: 'text/event-stream', body });
    },
  );
}

async function createConversation(page: Page): Promise<string> {
  const response = await page.request.post('/api/conversations', {
    data: { text: `Destination briefing ${uniqueTag()}` },
    timeout: API_TIMEOUT_MS,
  });
  expect(response.status()).toBe(201);
  const body: unknown = await response.json();
  if (!isRecord(body) || typeof body.id !== 'string') {
    throw new Error('The created conversation has no id');
  }
  return body.id;
}

async function sendText(page: Page, text: string): Promise<void> {
  await expect(messageBox(page)).toBeEnabled({ timeout: UI_TIMEOUT_MS });
  await messageBox(page).fill(text);
  await page.getByRole('button', { name: 'Send', exact: true }).click();
}

async function requestPlan(
  page: Page,
  first: Frame[],
  sent: unknown[],
  later: Frame[][] = [],
): Promise<Locator> {
  const id = await createConversation(page);
  await stubTurns(page, [first, ...later], sent);
  await page.goto(`/c/${id}`);
  await expect(messageBox(page)).toBeVisible({ timeout: UI_TIMEOUT_MS });
  await sendText(page, 'Plan 4 days in Tokyo');
  const card = latestCard(page);
  await expect(card).toBeVisible({ timeout: UI_TIMEOUT_MS });
  return card;
}

test.describe('destination-briefing', () => {
  test.describe.configure({ timeout: TEST_TIMEOUT_MS });

  test(
    'E2E-1 [Happy Case] profile fields survive reopen and sign-out',
    { annotation: { type: 'covers', description: 'SC-1' } },
    async ({ browser }) => {
      const creds = requireCreds('E2E_USER_A');
      await asUser(browser, creds, async (page) => {
        await putProfile(page, EMPTY_PROFILE);
        try {
          await page.goto('/');
          await expect(messageBox(page)).toBeVisible({ timeout: UI_TIMEOUT_MS });
          await openProfile(page);
          await fillProfile(page, FILLED_PROFILE);
          await saveProfile(page);
          await closeProfile(page);

          await openProfile(page);
          await expectProfileShown(page, FILLED_PROFILE);
          await closeProfile(page);

          await page.getByRole('button', { name: 'Logout', exact: true }).click();
          await expect(page).toHaveURL(/\/login$/, { timeout: API_TIMEOUT_MS });
          await page.context().clearCookies();
          expect(await signIn(page, creds)).toBe('chat');

          await openProfile(page);
          await expectProfileShown(page, FILLED_PROFILE);
        } finally {
          await restoreProfile(page);
        }
      });
    },
  );

  test(
    'E2E-2 [Happy Case] the card briefing shows the easier passport rule, advisory and sources',
    { annotation: { type: 'covers', description: 'SC-2' } },
    async ({ browser }) => {
      await asUser(browser, requireCreds('E2E_USER_A'), async (page) => {
        const card = await requestPlan(page, planTurn(EASIER_PASSPORT_BRIEFING), []);
        const briefing = briefingOf(card);
        const visaLink = briefing.getByRole('link', { name: VISA_LINK.title });
        const advisoryLink = briefing.getByRole('link', { name: ADVISORY_LINK.title });
        const issuer = briefing.getByText('Issued by Ministry of Foreign Affairs');

        await expect(briefing).toBeVisible({ timeout: UI_TIMEOUT_MS });
        await expect(briefing.getByText('No visa needed', { exact: true })).toBeVisible();
        await expect(briefing.getByText('Passport: French', { exact: true })).toBeVisible();
        await expect(briefing.getByText('Passport: Vietnamese')).toHaveCount(0);
        await expect(issuer).toBeVisible();
        await expect(visaLink).toHaveAttribute('href', VISA_LINK.url);
        await expect(advisoryLink).toHaveAttribute('href', ADVISORY_LINK.url);
        await expect(briefing.getByText(CHECK_SOURCES)).toBeVisible();
      });
    },
  );

  test(
    'E2E-3 [Happy Case] the card lists a trip-date event once with name, date, place and link',
    { annotation: { type: 'covers', description: 'SC-3' } },
    async ({ browser }) => {
      await asUser(browser, requireCreds('E2E_USER_A'), async (page) => {
        const card = await requestPlan(page, planTurn(EVENTS_BRIEFING), []);
        const briefing = briefingOf(card);
        const fair = briefing.getByRole('link', { name: 'Tokyo Food Fair' });

        await expect(briefing).toBeVisible({ timeout: UI_TIMEOUT_MS });
        await expect(fair).toHaveCount(1);
        await expect(fair).toHaveAttribute('href', 'https://events.example/food-fair');
        await expect(briefing.getByText('2027-03-10', { exact: true })).toBeVisible();
        await expect(briefing.getByText('Ueno Park', { exact: true })).toBeVisible();
        await expect(briefing.getByText(CHECK_SOURCES)).toBeVisible();
      });
    },
  );

  test(
    'E2E-9 [Happy Case] cleared nationality and home city stay empty in the dialog',
    { annotation: { type: 'covers', description: 'SC-9' } },
    async ({ browser }) => {
      await withUserA(browser, async (page) => {
        await putProfile(page, NATIONALITY_AND_CITY);
        await page.goto('/');
        await expect(messageBox(page)).toBeVisible({ timeout: UI_TIMEOUT_MS });
        await openProfile(page);
        await expectProfileShown(page, NATIONALITY_AND_CITY);

        await profileField(page, 'nationality').fill('');
        await profileField(page, 'homeCity').fill('');
        await saveProfile(page);
        await closeProfile(page);
        await page.reload();
        await expect(messageBox(page)).toBeVisible({ timeout: UI_TIMEOUT_MS });
        await openProfile(page);

        await expectProfileShown(page, EMPTY_PROFILE);
        expect(await readProfile(page)).toEqual(EMPTY_PROFILE);
      });
    },
  );

  test(
    'E2E-10 the card shows flights, hotel, days, map and Approve when no briefing arrives',
    {
      annotation: {
        type: 'covers',
        description: 'Constraint: the plan card works as today when the briefing cannot be built',
      },
    },
    async ({ browser }) => {
      await asUser(browser, requireCreds('E2E_USER_A'), async (page) => {
        const sent: unknown[] = [];
        const card = await requestPlan(page, planTurn(null), sent);
        const tripMap = card.getByRole('region', { name: 'Trip map' });
        const points = card.getByRole('list', { name: 'Map points' }).locator('li');
        const approve = pillButton(page, 'Approve');

        await expect(optionGroup(card, 'Flight options')).toBeVisible({ timeout: UI_TIMEOUT_MS });
        await expect(optionGroup(card, 'Hotel options')).toBeVisible();
        await expect(card.getByRole('region', { name: 'Day 2027-03-10' })).toBeVisible();
        await expect(tripMap.or(card.getByText(MAP_NOTICE))).toBeVisible();
        await expect(points).toHaveText(['Hotel: Hotel one', 'Day 1 stop 1: Senso-ji']);
        await expect(briefingOf(card)).toHaveCount(0);
        await expect(card.getByRole('status')).toHaveCount(0);
        await expect(approve).toBeVisible({ timeout: UI_TIMEOUT_MS });

        await approve.click();

        await expect.poll(() => sent.length, { timeout: API_TIMEOUT_MS }).toBe(2);
        expect(sent[1]).toEqual({
          text: 'Approve',
          action: { type: 'approve', cardId: CARD_ID, flightId: 'f1', hotelId: 'h1' },
        });
      });
    },
  );

  test(
    'E2E-12 another user cannot see or change a profile',
    {
      annotation: {
        type: 'covers',
        description: 'Constraint: only its owner can see or change a profile',
      },
    },
    async ({ browser }) => {
      const credsB = requireCreds('E2E_USER_B');
      await withUserA(browser, async (pageA) => {
        await putProfile(pageA, FILLED_PROFILE);
        const idOfA = await readUserId(pageA);
        await asUser(browser, credsB, async (pageB) => {
          await putProfile(pageB, EMPTY_PROFILE);
          try {
            expect(await readProfile(pageB)).toEqual(EMPTY_PROFILE);

            const foreignPath = `/api/users/${idOfA}/profile`;
            const peek = await pageB.request.get(foreignPath, { timeout: API_TIMEOUT_MS });
            expect(peek.ok()).toBe(false);
            expect(await peek.text()).not.toContain(OWN_CITY);
            const change = await pageB.request.put(foreignPath, {
              data: OTHER_PROFILE,
              timeout: API_TIMEOUT_MS,
            });
            expect(change.ok()).toBe(false);

            await putProfile(pageB, OTHER_PROFILE);
            expect(await readProfile(pageB)).toEqual(OTHER_PROFILE);
          } finally {
            await restoreProfile(pageB);
          }
        });
        expect(await readProfile(pageA)).toEqual(FILLED_PROFILE);
      });
    },
  );

  test(
    'E2E-13 the card visa part asks to add a nationality when none is known',
    {
      annotation: {
        type: 'covers',
        description: 'In scope: with no nationality the card visa part asks the user to add one',
      },
    },
    async ({ browser }) => {
      await asUser(browser, requireCreds('E2E_USER_A'), async (page) => {
        const card = await requestPlan(page, planTurn(NATIONALITY_BRIEFING), []);
        const briefing = briefingOf(card);
        const ask = briefing.getByText('Add your nationality in Profile');

        await expect(briefing).toBeVisible({ timeout: UI_TIMEOUT_MS });
        await expect(ask).toBeVisible();
        await expect(briefing.getByText(/^Passport: /)).toHaveCount(0);
        await expect(briefing.getByText(CHECK_SOURCES)).toBeVisible();
      });
    },
  );
});
