import { describe, expect, it } from 'vitest';
import type { ArtifactItem, Briefing, ReviewPin } from '../api/schemas';
import type { StreamEvent } from '../api/sse';
import { makeCard } from '../test/planCard';
import {
  applyBriefing,
  applyEvent,
  applyMapPins,
  latestCardIndex,
  newMessage,
} from './chatMessages';

const started: StreamEvent = { type: 'tool_call', kind: 'tool', name: 'search', status: 'started' };
const finished: StreamEvent = { ...started, status: 'finished' };

const briefing: Briefing = {
  visa: {
    passport: 'Vietnamese',
    need: 'none',
    summary: 'Visa-free for 30 days.',
    links: [{ title: 'Embassy page', url: 'https://visa.example.com/jp' }],
  },
  needsNationality: false,
  advisory: null,
  events: [],
};

describe('newMessage', () => {
  it('builds a message with the given role and text and empty fields', () => {
    expect(newMessage('user', 'hi')).toEqual({
      role: 'user',
      text: 'hi',
      toolCalls: [],
      planCard: null,
      pills: [],
      sources: [],
      artifacts: [],
    });
    expect(newMessage('assistant').text).toBe('');
  });
});

describe('applyEvent', () => {
  it('appends token text', () => {
    const next = applyEvent(newMessage('assistant', 'Hel'), { type: 'token', text: 'lo' });
    expect(next.text).toBe('Hello');
  });

  it('flips the last open call with that name when finished', () => {
    let message = newMessage('assistant');
    message = applyEvent(message, started);
    message = applyEvent(message, started);
    message = applyEvent(message, finished);
    expect(message.toolCalls.map((call) => call.status)).toEqual(['started', 'finished']);
  });

  it('appends a finished call when none is open', () => {
    const next = applyEvent(newMessage('assistant'), finished);
    expect(next.toolCalls).toEqual([{ kind: 'tool', name: 'search', status: 'finished' }]);
  });

  it('appends artifacts', () => {
    const artifact: ArtifactItem = {
      id: 'a1',
      format: 'csv',
      fileName: 'trip.csv',
      url: '/x',
      draft: false,
    };
    const next = applyEvent(newMessage('assistant'), { type: 'artifact', artifact });
    expect(next.artifacts).toEqual([artifact]);
  });

  it('returns the same object for map_pins, briefing and done', () => {
    const message = newMessage('assistant');
    expect(applyEvent(message, { type: 'map_pins', cardId: 'c', pins: [] })).toBe(message);
    expect(applyEvent(message, { type: 'briefing', cardId: 'c', briefing })).toBe(message);
    expect(applyEvent(message, { type: 'done' })).toBe(message);
  });

  it('stores a new plan card as waiting for its briefing', () => {
    const card = makeCard();

    const next = applyEvent(newMessage('assistant'), { type: 'plan_card', card });

    expect(next.planCard).toEqual({ ...card, briefingPending: true });
  });

  it('clears the pending briefing flag at done and keeps the rest of the card', () => {
    const card = makeCard();
    const waiting = applyEvent(newMessage('assistant'), { type: 'plan_card', card });

    const done = applyEvent(waiting, { type: 'done' });

    expect(done.planCard).toEqual({ ...card, briefingPending: false });
    expect(done.planCard?.briefingPending).toBe(false);
  });

  it('leaves a card that is not waiting untouched at done', () => {
    const message = { ...newMessage('assistant'), planCard: makeCard() };

    expect(applyEvent(message, { type: 'done' })).toBe(message);
  });
});

describe('latestCardIndex', () => {
  it('finds the last message with a plan card, or -1', () => {
    const withCard = { ...newMessage('assistant'), planCard: makeCard() };
    expect(latestCardIndex([withCard, newMessage('user', 'x')])).toBe(0);
    expect(latestCardIndex([newMessage('user', 'x')])).toBe(-1);
  });
});

describe('applyMapPins', () => {
  it('replaces a same-name pin only on the matching card id', () => {
    const oldPin: ReviewPin = { name: 'Cafe', kind: 'restaurant', lat: 1, lon: 1 };
    const keep: ReviewPin = { name: 'Park', kind: 'place', lat: 2, lon: 2 };
    const newPin: ReviewPin = { ...oldPin, lat: 3, lon: 3 };
    const a = {
      ...newMessage('assistant'),
      planCard: makeCard({ id: 'a', reviewPins: [oldPin, keep] }),
    };
    const b = { ...newMessage('assistant'), planCard: makeCard({ id: 'b', reviewPins: [oldPin] }) };
    const result = applyMapPins([a, b], 'a', [newPin]);
    expect(result[0]?.planCard?.reviewPins).toEqual([keep, newPin]);
    expect(result[1]).toBe(b);
  });
});

describe('applyBriefing', () => {
  it('sets the briefing and clears the pending flag on the card with that id only', () => {
    const waiting = (id: string) => ({
      ...newMessage('assistant'),
      planCard: { ...makeCard({ id }), briefingPending: true },
    });
    const a = waiting('a');
    const b = waiting('b');

    const result = applyBriefing([a, b], 'a', briefing);

    expect(result[0]?.planCard).toEqual({
      ...makeCard({ id: 'a' }),
      briefing,
      briefingPending: false,
    });
    expect(result[1]).toBe(b);
  });

  it('changes nothing for an unknown card id', () => {
    const user = newMessage('user', 'hi');
    const message = {
      ...newMessage('assistant'),
      planCard: { ...makeCard({ id: 'a' }), briefingPending: true },
    };

    const result = applyBriefing([user, message], 'missing', briefing);

    expect(result[0]).toBe(user);
    expect(result[1]).toBe(message);
  });
});
