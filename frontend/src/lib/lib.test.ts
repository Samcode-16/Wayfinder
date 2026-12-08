import { afterEach, describe, expect, it, vi } from 'vitest';
import { initialState, reducer, type AgentState } from './agent';
import { getHealth, sendItineraryEmail, streamChat } from './api';
import { clock, dateRange, duration, money, parseDay } from './format';
import { buildICS } from './ics';
import { parseBlock, parseSSE } from './sse';
import type { TripData } from './types';

function streamOf(...chunks: string[]) {
  const enc = new TextEncoder();
  return new ReadableStream<Uint8Array>({
    start(c) {
      chunks.forEach((x) => c.enqueue(enc.encode(x)));
      c.close();
    },
  });
}

describe('sse', () => {
  it('parses events split across chunk boundaries', async () => {
    const out = [];
    for await (const e of parseSSE(streamOf('event: step\ndata: {"no', 'de":"flights"}\n\nevent: done\r\ndata: {}\r\n\r\n'))) out.push(e);
    expect(out).toEqual([
      { event: 'step', data: { node: 'flights' } },
      { event: 'done', data: {} },
    ]);
  });
  it('ignores malformed blocks', () => {
    expect(parseBlock('event: x\ndata: {oops')).toBeNull();
    expect(parseBlock(': keepalive')).toBeNull();
  });
});

describe('reducer', () => {
  const started = reducer(initialState, { type: 'run_start', mode: 'full' });

  it('tracks parallel steps on the latest timeline', () => {
    let s = reducer(started, { type: 'step', node: 'flights', status: 'start' });
    s = reducer(s, { type: 'step', node: 'hotels', status: 'start' });
    s = reducer(s, { type: 'step', node: 'flights', status: 'done', detail: '6 options' });
    const t = s.items.find((i) => i.type === 'timeline');
    expect(t && t.type === 'timeline' && [t.steps.flights, t.steps.hotels]).toEqual([
      { status: 'done', detail: '6 options' },
      { status: 'running', detail: undefined },
    ]);
  });

  it('merges updates and de-duplicates warnings', () => {
    let s = reducer(started, { type: 'update', data: { flights: [{ id: 'a' }], warnings: ['demo'] } });
    s = reducer(s, { type: 'update', data: { hotels: [{ id: 'h' }], warnings: ['demo', 'fx'] } });
    expect(s.trip.warnings).toEqual(['demo', 'fx']);
    expect(s.trip.flights).toHaveLength(1);
    expect(s.trip.hotels).toHaveLength(1);
  });

  it('turns interrupts into assistant messages (and an approval card)', () => {
    const clarify = reducer(started, {
      type: 'interrupt',
      value: { type: 'clarify', missing: ['dates'], questions: ['When?'], request: { travelers: 1, currency: 'USD', interests: [] } },
    });
    expect(clarify.items.at(-1)).toMatchObject({ type: 'assistant', text: 'When?' });
    const approval = reducer(started, {
      type: 'interrupt',
      value: { type: 'approval', selection: null, plan: { title: 't', summary: 'sum', days: [], tips: [] } },
    });
    expect(approval.items.map((i) => i.type).slice(-2)).toEqual(['assistant', 'approval']);
  });

  it('a new full run clears old results but a revise keeps them', () => {
    const withData: AgentState = { ...started, trip: { ...started.trip, flights: [{ id: 'x' } as never] } };
    expect(reducer(withData, { type: 'run_start', mode: 'full' }).trip.flights).toHaveLength(0);
    expect(reducer(withData, { type: 'run_start', mode: 'revise' }).trip.flights).toHaveLength(1);
  });

  it('updates selection when a different flight or hotel is selected', () => {
    const withTrip = reducer(started, {
      type: 'update',
      data: {
        flights: [{ id: 'f1', price: 200 } as never, { id: 'f2', price: 150 } as never],
        hotels: [{ id: 'h1', price_per_night: 300 } as never, { id: 'h2', price_per_night: 120 } as never],
        selection: {
          flight_id: 'f1',
          hotel_id: 'h1',
          flights_cost: 200,
          hotel_cost: 300,
          daily_cost: 200,
          total: 700,
          within_budget: true,
          currency: 'EUR',
          notes: [],
        },
      },
    });

    const updated = reducer(withTrip, {
      type: 'update',
      data: {
        selection: {
          ...withTrip.trip.selection,
          hotel_id: 'h2',
          hotel_cost: 120,
          total: 520,
        },
      },
    });

    expect(updated.trip.selection?.hotel_id).toBe('h2');
    expect(updated.trip.selection?.hotel_cost).toBe(120);
    expect(updated.trip.selection?.total).toBe(520);
  });

  it('adds an email prompt item when plan is approved or email is requested', () => {
    const approved = reducer(started, { type: 'approved' });
    expect(approved.approved).toBe(true);
    expect(approved.items.some((i) => i.type === 'email_prompt')).toBe(true);

    const asked = reducer(started, { type: 'prompt_email' });
    expect(asked.items.some((i) => i.type === 'email_prompt')).toBe(true);
  });
});

describe('ics', () => {
  it('builds a valid calendar with one event per item plus the trip', () => {
    const trip: TripData = {
      flights: [], hotels: [], activities: [], weather: [], warnings: [],
      plan: {
        title: 'Amsterdam, with canals; museums', summary: '', tips: [],
        days: [{ date: '2026-12-01', theme: 'x', items: [
          { time_of_day: 'morning', title: 'Rijksmuseum', description: 'Art, lots of it', place: 'Rijksmuseum' },
          { time_of_day: 'evening', title: 'Dinner', description: 'x' },
        ] }],
      },
    };
    const ics = buildICS(trip, new Date('2026-11-01T10:00:00Z'));
    expect(ics.match(/BEGIN:VEVENT/g)).toHaveLength(3);
    expect(ics).toContain('DTSTART:20261201T090000');
    expect(ics).toContain('DTEND;VALUE=DATE:20261202');
    expect(ics).toContain('SUMMARY:Amsterdam\\, with canals\\; museums');
    expect(ics.endsWith('END:VCALENDAR\r\n')).toBe(true);
  });
});

describe('format', () => {
  it('formats currency, durations, clocks, and local date ranges', () => {
    expect(money(1234.6, 'INVALID')).toBe('1235 INVALID');
    expect(duration(150)).toBe('2h 30m');
    expect(duration(120)).toBe('2h');
    expect(clock('2026-11-01 09:45')).toBe('09:45');
    expect(clock(null)).toBeNull();

    const d = parseDay('2026-11-05');
    expect([d.getFullYear(), d.getMonth(), d.getDate()]).toEqual([2026, 10, 5]);
    expect(dateRange('2026-11-01', '2026-11-05')).toContain('1–5');
    expect(dateRange('2026-11-28', '2026-12-03')).toContain('28');
  });
});

describe('reducer email interrupts', () => {
  it('handles ask_email and email_confirmation interrupts', () => {
    const started = reducer(initialState, { type: 'run_start', mode: 'full' });
    const ask = reducer(started, {
      type: 'interrupt',
      value: { type: 'ask_email', message: 'What email address?' },
    });
    expect(ask.items.map((i) => i.type).slice(-2)).toEqual(['assistant', 'email_prompt']);

    const conf = reducer(ask, {
      type: 'interrupt',
      value: { type: 'email_confirmation', message: 'Sent!', email: 'a@b.com' },
    });
    expect(conf.items.at(-1)).toMatchObject({ type: 'assistant', text: 'Sent!' });
  });
});

describe('api client', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('fetches health, streams chat SSE, and handles email errors', async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce({ ok: true, json: async () => ({ status: 'ok', llm_providers: ['groq'], live_travel_data: false }) })
      .mockResolvedValueOnce({ ok: true, body: streamOf('event: thread\ndata: {"thread_id":"t1"}\n\nevent: done\ndata: {}\n\n') })
      .mockResolvedValueOnce({ ok: false, status: 400, json: async () => ({ detail: 'Invalid email' }) });
    vi.stubGlobal('fetch', fetchMock);

    const h = await getHealth();
    expect(h.status).toBe('ok');

    const events = [];
    for await (const ev of streamChat({ message: 'hi' }, new AbortController().signal)) events.push(ev);
    expect(events).toEqual([
      { event: 'thread', data: { thread_id: 't1' } },
      { event: 'done', data: {} },
    ]);

    await expect(sendItineraryEmail({ email: 'bad' })).rejects.toThrow('Invalid email');
  });
});
