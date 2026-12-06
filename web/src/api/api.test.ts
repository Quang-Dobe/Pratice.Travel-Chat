import { HttpResponse, http } from 'msw';
import { setupServer } from 'msw/node';
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest';
import {
  ApiError,
  clearStarters,
  getConversation,
  getProfile,
  getStarters,
  loadAppData,
  NotInvitedError,
  saveProfile,
  sendMessage,
  setStarters,
  UnauthorizedError,
} from './api';
import { parseSseFrames, type StreamEvent } from './sse';

const encoder = new TextEncoder();

const planCard = {
  id: 'card1',
  status: 'open',
  flights: [
    {
      id: 'f1',
      summary: 'Direct',
      priceUsd: 320.5,
      deepLink: 'https://example.com/f1',
      legs: [],
      location: null,
    },
  ],
  hotels: [
    {
      id: 'h1',
      summary: 'Hotel one',
      priceUsd: 400,
      deepLink: 'https://example.com/h1',
      legs: [],
      location: null,
    },
  ],
  picked: { flightId: 'f1', hotelId: 'h1' },
  days: [
    {
      date: '2026-11-01',
      activities: ['Temple'],
      weather: 'no forecast available yet',
      costUsd: 90,
      stops: [],
    },
  ],
  reviewPins: [],
  briefing: null,
  budget: {
    flightUsd: 400,
    hotelUsd: 400,
    dailyUsd: 90,
    totalUsd: 890,
    budgetUsd: null,
    overBudget: false,
  },
};

const server = setupServer();

beforeAll(() => server.listen({ onUnhandledRequest: 'error' }));
afterEach(() => server.resetHandlers());
afterAll(() => server.close());

function streamOf(chunks: string[]) {
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(encoder.encode(chunk));
      }
      controller.close();
    },
  });
}

function serveStream(chunks: string[]) {
  server.use(
    http.post(
      '*/api/conversations/c1/messages',
      () =>
        new HttpResponse(streamOf(chunks), {
          headers: { 'Content-Type': 'text/event-stream' },
        }),
    ),
  );
}

async function collect(): Promise<StreamEvent[]> {
  const events: StreamEvent[] = [];
  for await (const event of sendMessage('c1', 'hi')) {
    events.push(event);
  }
  return events;
}

describe('parseSseFrames', () => {
  it('parses several frames in one chunk', () => {
    const { events, rest } = parseSseFrames(
      'event: token\ndata: {"text":"a"}\n\nevent: token\ndata: {"text":"b"}\n\nevent: done\ndata: {}\n\n',
    );

    expect(events).toEqual([
      { type: 'token', text: 'a' },
      { type: 'token', text: 'b' },
      { type: 'done' },
    ]);
    expect(rest).toBe('');
  });

  it('keeps an incomplete frame as the rest', () => {
    const first = parseSseFrames('event: token\ndata: {"te');
    expect(first.events).toEqual([]);

    const second = parseSseFrames(`${first.rest}xt":"a"}\n\n`);
    expect(second.events).toEqual([{ type: 'token', text: 'a' }]);
  });

  it('handles CRLF line endings split across chunks', () => {
    const first = parseSseFrames('event: token\r');
    const second = parseSseFrames(`${first.rest}\ndata: {"text":"a"}\r\n\r\n`);

    expect(second.events).toEqual([{ type: 'token', text: 'a' }]);
  });

  it('ignores comment lines and comment-only frames', () => {
    const { events } = parseSseFrames(
      ': keep-alive\n\n: note\nevent: token\ndata: {"text":"a"}\n\n',
    );

    expect(events).toEqual([{ type: 'token', text: 'a' }]);
  });

  it('parses the tool_call, plan_card, pills and notice events', () => {
    const { events } = parseSseFrames(
      [
        'event: tool_call\ndata: {"kind":"retrieve","name":"flights__search","status":"started"}\n\n',
        `event: plan_card\ndata: ${JSON.stringify(planCard)}\n\n`,
        'event: pills\ndata: {"items":[{"text":"Approve","action":"approve"},{"text":"Reject","action":"reject"},{"text":"Add a hotel","action":null}]}\n\n',
        'event: notice\ndata: {"message":"The AI model is not configured."}\n\n',
      ].join(''),
    );

    expect(events).toEqual([
      { type: 'tool_call', kind: 'retrieve', name: 'flights__search', status: 'started' },
      { type: 'plan_card', card: planCard },
      {
        type: 'pills',
        items: [
          { text: 'Approve', action: 'approve' },
          { text: 'Reject', action: 'reject' },
          { text: 'Add a hotel', action: null },
        ],
      },
      { type: 'notice', message: 'The AI model is not configured.' },
    ]);
  });

  it('accepts an empty pills list', () => {
    expect(parseSseFrames('event: pills\ndata: {"items":[]}\n\n').events).toEqual([
      { type: 'pills', items: [] },
    ]);
  });

  it('ignores an unknown event, even with a payload that is not json', () => {
    const { events } = parseSseFrames(
      'event: approval\ndata: {"id":"a1","stop":"brief","options":[]}\n\nevent: future\ndata: nope\n\nevent: token\ndata: {"text":"a"}\n\n',
    );

    expect(events).toEqual([{ type: 'token', text: 'a' }]);
  });

  it('parses a sources event, keeps https links only and caps them at three', () => {
    const links = [
      { title: 'One', url: 'https://example.com/1' },
      { title: 'Plain', url: 'http://example.com/2' },
      { title: 'Script', url: 'javascript:alert(1)' },
      { title: 'Two', url: 'https://example.com/3' },
      { title: 'Three', url: 'https://example.com/4' },
      { title: 'Four', url: 'https://example.com/5' },
    ];
    const items = [
      { subject: 'Ramen Bar', links },
      { subject: 'Only bad', links: [{ title: 'Bad', url: 'http://example.com' }] },
    ];

    const { events } = parseSseFrames(`event: sources\ndata: ${JSON.stringify({ items })}\n\n`);

    expect(events).toEqual([
      {
        type: 'sources',
        items: [
          {
            subject: 'Ramen Bar',
            links: [
              { title: 'One', url: 'https://example.com/1' },
              { title: 'Two', url: 'https://example.com/3' },
              { title: 'Three', url: 'https://example.com/4' },
            ],
          },
        ],
      },
    ]);
  });

  it('parses an artifact event', () => {
    const artifact = {
      id: 'e1',
      format: 'docx',
      fileName: 'trip.docx',
      url: '/api/conversations/c1/exports/e1',
      draft: true,
    };

    const { events } = parseSseFrames(`event: artifact\ndata: ${JSON.stringify(artifact)}\n\n`);

    expect(events).toEqual([{ type: 'artifact', artifact }]);
  });

  it('rejects an artifact url outside the conversations api or with a bad format', () => {
    const artifact = {
      id: 'e1',
      format: 'docx',
      fileName: 'trip.docx',
      url: '/api/conversations/c1/exports/e1',
      draft: false,
    };
    for (const bad of [
      { url: 'https://evil.example.com/trip.docx' },
      { url: '/other/c1/exports/e1' },
      { format: 'exe' },
    ]) {
      expect(() =>
        parseSseFrames(`event: artifact\ndata: ${JSON.stringify({ ...artifact, ...bad })}\n\n`),
      ).toThrow();
    }
  });

  it('rejects a non-https deepLink and a bad tool_call status', () => {
    for (const deepLink of ['http://example.com', 'javascript:alert(1)']) {
      const card = { ...planCard, flights: [{ ...planCard.flights[0], deepLink }] };
      expect(() => parseSseFrames(`event: plan_card\ndata: ${JSON.stringify(card)}\n\n`)).toThrow();
    }
    expect(() =>
      parseSseFrames(
        'event: tool_call\ndata: {"kind":"retrieve","name":"flights__search","status":"failed"}\n\n',
      ),
    ).toThrow();
    expect(() =>
      parseSseFrames(
        'event: tool_call\ndata: {"kind":"flights","name":"search_flights","status":"failed"}\n\n',
      ),
    ).toThrow();
  });

  it('parses a map_pins event', () => {
    const pins = [{ name: 'Ramen Bar', kind: 'restaurant', lat: 35.68, lon: 139.76 }];

    const { events } = parseSseFrames(
      `event: map_pins\ndata: ${JSON.stringify({ cardId: 'card1', pins })}\n\n`,
    );

    expect(events).toEqual([{ type: 'map_pins', cardId: 'card1', pins }]);
  });

  it('rejects a map_pins event with a bad kind or an out-of-range coordinate', () => {
    for (const pin of [
      { name: 'A', kind: 'museum', lat: 1, lon: 1 },
      { name: 'A', kind: 'place', lat: 91, lon: 1 },
      { name: 'A', kind: 'place', lat: 1, lon: -181 },
    ]) {
      expect(() =>
        parseSseFrames(
          `event: map_pins\ndata: ${JSON.stringify({ cardId: 'card1', pins: [pin] })}\n\n`,
        ),
      ).toThrow();
    }
  });

  it('parses a briefing event and keeps only the fields the card shows', () => {
    const briefing = {
      visa: {
        passport: 'Vietnamese',
        need: 'none',
        kind: 'visa-free',
        summary: 'Visa-free for 30 days.',
        links: [{ title: 'Embassy page', url: 'https://visa.example.com/jp' }],
      },
      needsNationality: false,
      advisory: {
        issuer: 'US State Department',
        summary: 'Exercise normal precautions.',
        links: [{ title: 'Advisory page', url: 'https://advisory.example.com/jp' }],
      },
      events: [
        {
          name: 'Lantern Festival',
          date: '2026-11-02',
          place: 'Ueno Park',
          url: 'https://events.example.com/lantern',
          source: 'ticketmaster',
        },
      ],
    };

    const { events } = parseSseFrames(
      `event: briefing\ndata: ${JSON.stringify({ cardId: 'card1', briefing })}\n\n`,
    );

    expect(events).toEqual([
      {
        type: 'briefing',
        cardId: 'card1',
        briefing: {
          visa: {
            passport: 'Vietnamese',
            need: 'none',
            summary: 'Visa-free for 30 days.',
            links: [{ title: 'Embassy page', url: 'https://visa.example.com/jp' }],
          },
          needsNationality: false,
          advisory: briefing.advisory,
          events: [
            {
              name: 'Lantern Festival',
              date: '2026-11-02',
              place: 'Ueno Park',
              url: 'https://events.example.com/lantern',
            },
          ],
        },
      },
    ]);
  });

  it('defaults the parts a briefing event leaves out', () => {
    const { events } = parseSseFrames(
      'event: briefing\ndata: {"cardId":"card1","briefing":{"needsNationality":true}}\n\n',
    );

    expect(events).toEqual([
      {
        type: 'briefing',
        cardId: 'card1',
        briefing: { visa: null, needsNationality: true, advisory: null, events: [] },
      },
    ]);
  });

  it('drops non-https briefing links and events and caps each link list at three', () => {
    const links = [
      { title: 'One', url: 'https://example.com/1' },
      { title: 'Plain', url: 'http://example.com/2' },
      { title: 'Script', url: 'javascript:alert(1)' },
      { title: 'Two', url: 'https://example.com/3' },
      { title: 'Three', url: 'https://example.com/4' },
      { title: 'Four', url: 'https://example.com/5' },
    ];
    const briefing = {
      visa: { passport: 'Vietnamese', need: 'evisa', summary: 'Apply online.', links },
      advisory: { issuer: 'UK FCDO', summary: 'Be careful.', links },
      events: [
        { name: 'Good', date: '2026-11-02', place: 'Park', url: 'https://events.example.com/a' },
        { name: 'Plain', date: '2026-11-03', place: 'Hall', url: 'http://events.example.com/b' },
        { name: 'Script', date: '2026-11-04', place: 'Hall', url: 'javascript:alert(1)' },
      ],
    };

    const { events } = parseSseFrames(
      `event: briefing\ndata: ${JSON.stringify({ cardId: 'card1', briefing })}\n\n`,
    );

    const parsed = events[0];
    if (parsed?.type !== 'briefing') {
      throw new Error('expected a briefing event');
    }
    const expectedLinks = [
      { title: 'One', url: 'https://example.com/1' },
      { title: 'Two', url: 'https://example.com/3' },
      { title: 'Three', url: 'https://example.com/4' },
    ];
    expect(parsed.briefing.visa?.links).toEqual(expectedLinks);
    expect(parsed.briefing.advisory?.links).toEqual(expectedLinks);
    expect(parsed.briefing.events).toEqual([
      { name: 'Good', date: '2026-11-02', place: 'Park', url: 'https://events.example.com/a' },
    ]);
  });

  it('rejects a briefing event with an unknown visa need', () => {
    const briefing = {
      visa: { passport: 'Vietnamese', need: 'maybe', summary: 'x', links: [] },
    };
    const frame = `event: briefing\ndata: ${JSON.stringify({ cardId: 'card1', briefing })}\n\n`;

    expect(() => parseSseFrames(frame)).toThrow();
  });

  it('parses a briefing carried on a plan card event', () => {
    const briefing = { visa: null, needsNationality: true, advisory: null, events: [] };

    const { events } = parseSseFrames(
      `event: plan_card\ndata: ${JSON.stringify({ ...planCard, briefing })}\n\n`,
    );

    expect(events).toEqual([{ type: 'plan_card', card: { ...planCard, briefing } }]);
  });

  it('parses the map fields of a plan card', () => {
    const leg = {
      from: { code: 'HND', name: 'Haneda', lat: 35.55, lon: 139.78 },
      to: { code: 'SIN', name: 'Changi' },
      departs: '2026-11-01T08:10:00',
      arrives: '2026-11-01T14:25:00',
    };
    const card = {
      ...planCard,
      flights: [{ ...planCard.flights[0], legs: [leg] }],
      hotels: [{ ...planCard.hotels[0], location: { lat: 35.7, lon: 139.7 } }],
      days: [{ ...planCard.days[0], stops: [{ name: 'Temple', lat: 35.71, lon: 139.8 }] }],
      reviewPins: [{ name: 'Ramen Bar', kind: 'restaurant', lat: 35.68, lon: 139.76 }],
    };

    const { events } = parseSseFrames(`event: plan_card\ndata: ${JSON.stringify(card)}\n\n`);

    expect(events).toEqual([
      {
        type: 'plan_card',
        card: {
          ...card,
          flights: [
            { ...card.flights[0], legs: [{ ...leg, to: { ...leg.to, lat: null, lon: null } }] },
          ],
        },
      },
    ]);
  });

  it('still parses a sprint-1-shaped card and defaults the map fields', () => {
    const { flights, hotels, days, reviewPins, ...rest } = planCard;
    void reviewPins;
    const old = {
      ...rest,
      flights: flights.map(({ id, summary, priceUsd, deepLink }) => ({
        id,
        summary,
        priceUsd,
        deepLink,
      })),
      hotels: hotels.map(({ id, summary, priceUsd, deepLink }) => ({
        id,
        summary,
        priceUsd,
        deepLink,
      })),
      days: days.map(({ date, activities, weather, costUsd }) => ({
        date,
        activities,
        weather,
        costUsd,
      })),
    };

    const { events } = parseSseFrames(`event: plan_card\ndata: ${JSON.stringify(old)}\n\n`);

    expect(events).toEqual([{ type: 'plan_card', card: planCard }]);
  });

  it('rejects malformed data', () => {
    expect(() => parseSseFrames('event: token\ndata: not-json\n\n')).toThrow();
    expect(() => parseSseFrames('event: token\ndata: {"text":1}\n\n')).toThrow();
  });
});

describe('loadAppData', () => {
  const me = { id: 'u1', name: 'Ada', email: 'ada@example.com' };

  it('returns the profile and history', async () => {
    server.use(
      http.get('*/api/users/me', () => HttpResponse.json(me)),
      http.get('*/api/conversations', () => HttpResponse.json({ items: [] })),
    );

    expect(await loadAppData()).toEqual({ me, conversations: [] });
  });

  it('reports not invited only when the profile is 404', async () => {
    server.use(
      http.get('*/api/users/me', () => new HttpResponse(null, { status: 404 })),
      http.get('*/api/conversations', () => HttpResponse.json({ items: [] })),
    );

    await expect(loadAppData()).rejects.toBeInstanceOf(NotInvitedError);
  });

  it('surfaces a 404 from the conversation list as ApiError, not not-invited', async () => {
    server.use(
      http.get('*/api/users/me', () => HttpResponse.json(me)),
      http.get('*/api/conversations', () => new HttpResponse(null, { status: 404 })),
    );

    const failure = await loadAppData().catch((error: unknown) => error);

    expect(failure).toBeInstanceOf(ApiError);
    expect(failure).not.toBeInstanceOf(NotInvitedError);
  });

  it('reports unauthorized when either call is 401', async () => {
    server.use(
      http.get('*/api/users/me', () => HttpResponse.json(me)),
      http.get('*/api/conversations', () => new HttpResponse(null, { status: 401 })),
    );

    await expect(loadAppData()).rejects.toBeInstanceOf(UnauthorizedError);
  });
});

describe('getConversation', () => {
  it('defaults the new fields for a payload without them', async () => {
    server.use(
      http.get('*/api/conversations/c1', () =>
        HttpResponse.json({
          id: 'c1',
          title: 'Hello',
          createdAt: '2026-10-01T00:00:00Z',
          messages: [{ role: 'assistant', text: 'Hi' }],
        }),
      ),
    );

    expect(await getConversation('c1')).toEqual({
      id: 'c1',
      title: 'Hello',
      createdAt: '2026-10-01T00:00:00Z',
      messages: [
        {
          role: 'assistant',
          text: 'Hi',
          toolCalls: [],
          planCard: null,
          pills: [],
          sources: [],
          artifacts: [],
        },
      ],
    });
  });

  it('parses sources and artifacts on a message', async () => {
    const artifact = {
      id: 'e1',
      format: 'xlsx',
      fileName: 'trip.xlsx',
      url: '/api/conversations/c1/exports/e1',
      draft: false,
    };
    const sources = [
      { subject: 'Ramen Bar', links: [{ title: 'Guide', url: 'https://x.test/a' }] },
    ];
    server.use(
      http.get('*/api/conversations/c1', () =>
        HttpResponse.json({
          id: 'c1',
          title: 'Hello',
          createdAt: '2026-10-01T00:00:00Z',
          messages: [{ role: 'assistant', text: 'Hi', sources, artifacts: [artifact] }],
        }),
      ),
    );

    const conversation = await getConversation('c1');

    expect(conversation.messages[0]?.sources).toEqual(sources);
    expect(conversation.messages[0]?.artifacts).toEqual([artifact]);
  });

  it('parses tool calls, the plan card and pill objects', async () => {
    server.use(
      http.get('*/api/conversations/c1', () =>
        HttpResponse.json({
          id: 'c1',
          title: 'Hello',
          createdAt: '2026-10-01T00:00:00Z',
          messages: [
            {
              role: 'assistant',
              text: 'Pick one',
              toolCalls: [{ name: 'hotels__search', kind: 'retrieve' }],
              planCard,
              pills: [{ text: 'Approve', action: 'approve' }, { text: 'Cheaper' }],
            },
          ],
        }),
      ),
    );

    const conversation = await getConversation('c1');

    expect(conversation).not.toHaveProperty('pendingApprovalId');
    expect(conversation.messages[0]).toEqual({
      role: 'assistant',
      text: 'Pick one',
      toolCalls: [{ name: 'hotels__search', kind: 'retrieve', status: 'finished' }],
      planCard,
      pills: [
        { text: 'Approve', action: 'approve' },
        { text: 'Cheaper', action: null },
      ],
      sources: [],
      artifacts: [],
    });
  });
});

describe('starters', () => {
  it('gets the starters and keeps at most four items', async () => {
    server.use(
      http.get('*/api/conversations/starters', () =>
        HttpResponse.json({ enabled: true, items: ['a', 'b', 'c', 'd', 'e'] }),
      ),
    );

    expect(await getStarters()).toEqual({ enabled: true, items: ['a', 'b', 'c', 'd'] });
  });

  it('rejects a starters payload of the wrong shape', async () => {
    server.use(
      http.get('*/api/conversations/starters', () => HttpResponse.json({ enabled: 'yes' })),
    );

    await expect(getStarters()).rejects.toThrow();
  });

  it('puts the setting with a json body and returns the stored value', async () => {
    let received: unknown;
    server.use(
      http.put('*/api/conversations/starters/setting', async ({ request }) => {
        received = await request.json();
        return HttpResponse.json({ enabled: false });
      }),
    );

    expect(await setStarters(false)).toBe(false);
    expect(received).toEqual({ enabled: false });
  });

  it('deletes the starter history', async () => {
    let method = '';
    server.use(
      http.delete('*/api/conversations/starters/history', ({ request }) => {
        method = request.method;
        return new HttpResponse(null, { status: 204 });
      }),
    );

    await expect(clearStarters()).resolves.toBeUndefined();
    expect(method).toBe('DELETE');
  });
});

describe('profile', () => {
  const me = { id: 'u1', name: 'Ada', email: 'ada@example.com' };

  it('gets the profile from GET /users/me and turns a missing field into null', async () => {
    let method = '';
    server.use(
      http.get('*/api/users/me', ({ request }) => {
        method = request.method;
        return HttpResponse.json({
          ...me,
          profile: { nationality: 'Vietnamese', homeCity: 'Hanoi' },
        });
      }),
    );

    expect(await getProfile()).toEqual({
      nationality: 'Vietnamese',
      secondPassport: null,
      homeCity: 'Hanoi',
      language: null,
    });
    expect(method).toBe('GET');
  });

  it('rejects a profile payload of the wrong shape', async () => {
    server.use(
      http.get('*/api/users/me', () => HttpResponse.json({ ...me, profile: { nationality: 7 } })),
    );

    await expect(getProfile()).rejects.toThrow();
  });

  it('rejects a user payload without a profile', async () => {
    server.use(http.get('*/api/users/me', () => HttpResponse.json(me)));

    await expect(getProfile()).rejects.toThrow();
  });

  it('puts trimmed json to /users/me, sends blanks as null and returns the stored profile', async () => {
    let method = '';
    let received: unknown;
    server.use(
      http.put('*/api/users/me', async ({ request }) => {
        method = request.method;
        received = await request.json();
        return HttpResponse.json({
          ...me,
          profile: {
            nationality: 'Vietnamese',
            secondPassport: null,
            homeCity: 'Hanoi',
            language: null,
          },
        });
      }),
    );

    const saved = await saveProfile({
      nationality: '  Vietnamese ',
      secondPassport: '   ',
      homeCity: 'Hanoi',
      language: null,
    });

    expect(method).toBe('PUT');
    expect(received).toEqual({
      nationality: 'Vietnamese',
      secondPassport: null,
      homeCity: 'Hanoi',
      language: null,
    });
    expect(saved).toEqual({
      nationality: 'Vietnamese',
      secondPassport: null,
      homeCity: 'Hanoi',
      language: null,
    });
  });

  it('surfaces a 422 on save as ApiError with the status', async () => {
    server.use(
      http.put('*/api/users/me', () =>
        HttpResponse.json({ title: 'Profile is invalid', status: 422 }, { status: 422 }),
      ),
    );

    await expect(
      saveProfile({ nationality: 'x', secondPassport: null, homeCity: null, language: null }),
    ).rejects.toMatchObject({ name: 'ApiError', status: 422 });
  });
});

describe('sendMessage', () => {
  async function drain(action?: Parameters<typeof sendMessage>[2]): Promise<unknown> {
    let received: unknown;
    server.use(
      http.post('*/api/conversations/c1/messages', async ({ request }) => {
        received = await request.json();
        return new HttpResponse(streamOf(['event: done\ndata: {}\n\n']), {
          headers: { 'Content-Type': 'text/event-stream' },
        });
      }),
    );
    for await (const event of sendMessage('c1', 'Approve', action)) {
      void event;
    }
    return received;
  }

  it('posts a null action for a plain message', async () => {
    expect(await drain()).toEqual({ text: 'Approve', action: null });
  });

  it('posts the approve action with the card and both picks', async () => {
    const action = { type: 'approve', cardId: 'card1', flightId: 'f1', hotelId: 'h1' } as const;

    expect(await drain(action)).toEqual({ text: 'Approve', action });
  });

  it('posts the reject action with the card id', async () => {
    const action = { type: 'reject', cardId: 'card1' } as const;

    expect(await drain(action)).toEqual({ text: 'Approve', action });
  });

  it('yields frames that are split across chunks', async () => {
    serveStream([
      'event: tok',
      'en\ndata: {"text":"Hel',
      'lo"}\n',
      '\nevent: token\ndata: {"text":" you"}\n\nevent: done\ndata: {}\n\n',
    ]);

    expect(await collect()).toEqual([
      { type: 'token', text: 'Hello' },
      { type: 'token', text: ' you' },
      { type: 'done' },
    ]);
  });

  it('ignores a comment line', async () => {
    serveStream([': ping\n\nevent: token\ndata: {"text":"a"}\n\nevent: done\ndata: {}\n\n']);

    expect(await collect()).toEqual([{ type: 'token', text: 'a' }, { type: 'done' }]);
  });

  it('ends the stream at done', async () => {
    serveStream([
      'event: token\ndata: {"text":"a"}\n\nevent: done\ndata: {}\n\nevent: token\ndata: {"text":"late"}\n\n',
    ]);

    expect(await collect()).toEqual([{ type: 'token', text: 'a' }, { type: 'done' }]);
  });

  it('rejects a stream that closes without done', async () => {
    serveStream(['event: token\ndata: {"text":"a"}\n\n']);

    await expect(collect()).rejects.toThrow('Stream ended before done');
  });

  it('rejects malformed data', async () => {
    serveStream(['event: token\ndata: {broken\n\n']);

    await expect(collect()).rejects.toThrow();
  });

  it.each([404, 422])('surfaces %i as ApiError before any frame', async (status) => {
    server.use(
      http.post('*/api/conversations/c1/messages', () => new HttpResponse(null, { status })),
    );

    await expect(collect()).rejects.toMatchObject({ name: 'ApiError', status });
    await expect(collect()).rejects.toBeInstanceOf(ApiError);
  });
});
