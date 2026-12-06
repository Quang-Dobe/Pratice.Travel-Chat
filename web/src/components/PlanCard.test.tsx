import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useEffect, useState } from 'react';
import { describe, expect, it, vi } from 'vitest';
import {
  type Briefing,
  NO_FORECAST,
  type Picked,
  type PlanCard as PlanCardData,
  type VisaNeed,
} from '../api/schemas';
import { makeCard } from '../test/planCard';
import { PlanCard } from './PlanCard';

vi.mock('react-map-gl/maplibre', () => ({
  Map: ({ onError }: { onError: () => void }) => {
    useEffect(() => {
      onError();
    }, [onError]);
    return null;
  },
  Marker: () => null,
  Source: () => null,
  Layer: () => null,
  NavigationControl: () => null,
  useMap: () => ({ current: undefined }),
}));

const baseCard: PlanCardData = makeCard({
  flights: [
    {
      id: 'f1',
      summary: 'Flight one',
      priceUsd: 500,
      deepLink: 'https://example.com/f1',
      legs: [],
      location: null,
    },
    {
      id: 'f2',
      summary: 'Flight two',
      priceUsd: 900,
      deepLink: 'https://example.com/f2',
      legs: [],
      location: null,
    },
  ],
  days: [
    {
      date: '2026-11-01',
      activities: ['Temple'],
      weather: '18C, 10% rain',
      costUsd: 90,
      stops: [],
    },
    {
      date: '2026-11-02',
      activities: ['Market'],
      weather: NO_FORECAST,
      costUsd: 90,
      stops: [],
    },
  ],
  budget: {
    flightUsd: 500,
    hotelUsd: 300,
    dailyUsd: 180,
    totalUsd: 980,
    budgetUsd: 2000,
    overBudget: false,
  },
});

const briefing: Briefing = {
  visa: {
    passport: 'Vietnamese',
    need: 'none',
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
    },
    {
      name: 'Food Fair',
      date: '2026-11-03',
      place: 'Shibuya Hall',
      url: 'https://events.example.com/food',
    },
  ],
};

const emptyBriefing: Briefing = {
  visa: null,
  needsNationality: false,
  advisory: null,
  events: [],
};

const OFFICIAL_NOTE = 'Not official advice — check official sources';
const UNAVAILABLE = 'Not available right now.';

function Harness({
  card = baseCard,
  interactive = true,
  onChange,
}: {
  card?: PlanCardData;
  interactive?: boolean;
  onChange?: (picked: Picked) => void;
}) {
  const [picked, setPicked] = useState<Picked>(card.picked);
  return (
    <PlanCard
      card={card}
      picked={picked}
      interactive={interactive}
      onPick={(next) => {
        setPicked(next);
        onChange?.(next);
      }}
    />
  );
}

describe('PlanCard', () => {
  it('lists flights and hotels as radios named by their summary', () => {
    render(<Harness />);

    const card = screen.getByRole('group', { name: 'Plan card' });
    const flights = within(card).getByRole('radiogroup', { name: 'Flight options' });
    const hotels = within(card).getByRole('radiogroup', { name: 'Hotel options' });
    expect(within(flights).getByRole('radio', { name: 'Flight one' })).toBeChecked();
    expect(within(hotels).getByRole('radio', { name: 'Hotel one' })).toBeChecked();
    expect(within(hotels).getByRole('radio', { name: 'Hotel two' })).not.toBeChecked();
  });

  it('recomputes the total from the picked flight and hotel', async () => {
    const seen: Picked[] = [];
    render(<Harness onChange={(picked) => seen.push(picked)} />);
    const budget = screen.getByRole('region', { name: 'Budget' });
    expect(within(budget).getByText('Total $980.00 of $2,000.00 budget')).toBeInTheDocument();
    expect(within(budget).getByText('Flight $500.00')).toBeInTheDocument();
    expect(within(budget).getByText('Hotel $300.00')).toBeInTheDocument();
    expect(within(budget).getByText('Daily $180.00')).toBeInTheDocument();

    await userEvent.click(screen.getByRole('radio', { name: 'Hotel two' }));

    expect(within(budget).getByText('Total $1,380.00 of $2,000.00 budget')).toBeInTheDocument();
    expect(within(budget).getByText('Hotel $700.00')).toBeInTheDocument();
    expect(seen.at(-1)).toEqual({ flightId: 'f1', hotelId: 'h2' });

    await userEvent.click(screen.getByRole('radio', { name: 'Flight two' }));

    expect(within(budget).getByText('Total $1,780.00 of $2,000.00 budget')).toBeInTheDocument();
    expect(within(budget).getByText('Flight $900.00')).toBeInTheDocument();
    expect(within(budget).queryByText(/not counted/)).not.toBeInTheDocument();
    expect(within(budget).queryByRole('alert')).not.toBeInTheDocument();
    expect(seen.at(-1)).toEqual({ flightId: 'f2', hotelId: 'h2' });
  });

  it('warns when the live total goes over the budget', async () => {
    const card = { ...baseCard, budget: { ...baseCard.budget, budgetUsd: 1200 } };
    render(<Harness card={card} />);
    const budget = screen.getByRole('region', { name: 'Budget' });
    expect(within(budget).queryByRole('alert')).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole('radio', { name: 'Hotel two' }));

    expect(within(budget).getByRole('alert')).toHaveTextContent(/over budget/i);
  });

  it('shows an estimated total and never warns when the user set no budget', async () => {
    const card = { ...baseCard, budget: { ...baseCard.budget, budgetUsd: null } };
    render(<Harness card={card} />);
    const budget = screen.getByRole('region', { name: 'Budget' });
    expect(within(budget).getByText('Estimated total $980.00')).toBeInTheDocument();

    await userEvent.click(screen.getByRole('radio', { name: 'Flight two' }));
    await userEvent.click(screen.getByRole('radio', { name: 'Hotel two' }));

    expect(within(budget).getByText('Estimated total $1,780.00')).toBeInTheDocument();
    expect(within(budget).queryByRole('alert')).not.toBeInTheDocument();
  });

  it('shows each day with activities, weather and cost', () => {
    render(<Harness />);

    const first = screen.getByRole('region', { name: 'Day 2026-11-01' });
    expect(within(first).getByText('Temple')).toBeInTheDocument();
    expect(within(first).getByText('18C, 10% rain')).toBeInTheDocument();
    expect(within(first).getByText('$90.00')).toBeInTheDocument();
    const second = screen.getByRole('region', { name: 'Day 2026-11-02' });
    expect(within(second).getByText(NO_FORECAST)).toBeInTheDocument();
  });

  it('opens booking links in a new tab with https hrefs', () => {
    render(<Harness />);

    const link = screen.getByRole('link', { name: 'Book Flight two' });
    expect(link).toHaveAttribute('href', 'https://example.com/f2');
    expect(link).toHaveAttribute('target', '_blank');
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
    expect(screen.getAllByRole('link')).toHaveLength(4);
  });

  it('keeps all content and shows a notice when the map fails to load', async () => {
    const card: PlanCardData = {
      ...baseCard,
      reviewPins: [{ name: 'Ramen Bar', kind: 'restaurant', lat: 35.68, lon: 139.76 }],
    };
    render(
      <PlanCard
        card={card}
        picked={card.picked}
        interactive={true}
        showMap={true}
        onPick={() => undefined}
      />,
    );

    expect(await screen.findByText('The map is unavailable right now.')).toBeInTheDocument();
    expect(screen.queryByRole('region', { name: 'Trip map' })).not.toBeInTheDocument();
    expect(screen.getByRole('radio', { name: 'Flight one' })).toBeChecked();
    expect(screen.getByRole('region', { name: 'Day 2026-11-01' })).toBeInTheDocument();
    expect(screen.getByRole('region', { name: 'Budget' })).toBeInTheDocument();
  });

  it('shows no map block at all when showMap is off', () => {
    render(<Harness />);

    expect(screen.queryByText('The map is unavailable right now.')).not.toBeInTheDocument();
  });

  it('shows a replaced card read-only and dimmed', async () => {
    const onChange: Picked[] = [];
    render(
      <Harness
        card={{ ...baseCard, status: 'replaced' }}
        interactive={false}
        onChange={(picked) => onChange.push(picked)}
      />,
    );

    expect(screen.getByText('Replaced')).toBeInTheDocument();
    expect(screen.getByRole('radio', { name: 'Hotel two' })).toBeDisabled();
    await userEvent
      .setup({ pointerEventsCheck: 0 })
      .click(screen.getByRole('radio', { name: 'Hotel two' }));
    expect(onChange).toEqual([]);
  });

  it('shows an approved card with the server total and the approved picks', () => {
    const card: PlanCardData = {
      ...baseCard,
      status: 'approved',
      picked: { flightId: 'f2', hotelId: 'h2' },
      budget: {
        flightUsd: 900,
        hotelUsd: 700,
        dailyUsd: 180,
        totalUsd: 1780,
        budgetUsd: 600,
        overBudget: true,
      },
    };
    render(
      <PlanCard card={card} picked={card.picked} interactive={false} onPick={() => undefined} />,
    );

    expect(screen.getByText('Approved')).toBeInTheDocument();
    expect(screen.getByRole('radio', { name: 'Hotel two' })).toBeChecked();
    expect(screen.getByRole('radio', { name: 'Hotel two' })).toBeDisabled();
    expect(screen.getByText('Total $1,780.00 of $600.00 budget')).toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent(/over budget/i);
  });

  it('shows the visa, advisory and events with their links and the official-sources note', () => {
    render(<Harness card={{ ...baseCard, briefing }} />);

    const block = screen.getByRole('region', { name: 'Destination briefing' });
    expect(within(block).getByText('No visa needed')).toBeInTheDocument();
    expect(within(block).getByText('Passport: Vietnamese')).toBeInTheDocument();
    expect(within(block).getByText('Visa-free for 30 days.')).toBeInTheDocument();
    expect(within(block).getByText('Issued by US State Department')).toBeInTheDocument();
    expect(within(block).getByText('Exercise normal precautions.')).toBeInTheDocument();
    expect(within(block).getByText('2026-11-02')).toBeInTheDocument();
    expect(within(block).getByText('Ueno Park')).toBeInTheDocument();
    expect(within(block).getByText('2026-11-03')).toBeInTheDocument();
    expect(within(block).getByText('Shibuya Hall')).toBeInTheDocument();
    expect(within(block).getByText(OFFICIAL_NOTE)).toBeInTheDocument();
    expect(within(block).queryByText(UNAVAILABLE)).not.toBeInTheDocument();
    expect(
      within(block)
        .getAllByRole('link')
        .map((link) => [link.textContent, link.getAttribute('href')]),
    ).toEqual([
      ['Embassy page', 'https://visa.example.com/jp'],
      ['Advisory page', 'https://advisory.example.com/jp'],
      ['Lantern Festival', 'https://events.example.com/lantern'],
      ['Food Fair', 'https://events.example.com/food'],
    ]);
  });

  it('opens every briefing link in a new tab without an opener', () => {
    render(<Harness card={{ ...baseCard, briefing }} />);

    const block = screen.getByRole('region', { name: 'Destination briefing' });
    const links = within(block).getAllByRole('link');
    expect(links).toHaveLength(4);
    for (const link of links) {
      expect(link).toHaveAttribute('target', '_blank');
      expect(link).toHaveAttribute('rel', 'noopener noreferrer');
    }
  });

  it('labels each visa need', () => {
    const labels: [VisaNeed, string][] = [
      ['none', 'No visa needed'],
      ['evisa', 'eVisa or ETA needed'],
      ['on_arrival', 'Visa on arrival'],
      ['required', 'Visa required'],
      ['unknown', 'Visa rule unclear'],
    ];
    for (const [need, label] of labels) {
      const visa = { passport: 'Vietnamese', summary: 'Rule.', links: [], need };
      const { unmount } = render(
        <Harness card={{ ...baseCard, briefing: { ...emptyBriefing, visa } }} />,
      );

      const block = screen.getByRole('region', { name: 'Destination briefing' });
      expect(within(block).getByText(label)).toBeInTheDocument();
      unmount();
    }
  });

  it('asks the user to add a nationality when none is known', () => {
    render(
      <Harness card={{ ...baseCard, briefing: { ...emptyBriefing, needsNationality: true } }} />,
    );

    const block = screen.getByRole('region', { name: 'Destination briefing' });
    expect(within(block).getByText('Add your nationality in Profile')).toBeInTheDocument();
    expect(within(block).getAllByText(UNAVAILABLE)).toHaveLength(2);
    expect(within(block).getByText(OFFICIAL_NOTE)).toBeInTheDocument();
  });

  it('marks every missing part as not available and still shows the official-sources note', () => {
    render(<Harness card={{ ...baseCard, briefing: emptyBriefing }} />);

    const block = screen.getByRole('region', { name: 'Destination briefing' });
    expect(within(block).getAllByText(UNAVAILABLE)).toHaveLength(3);
    expect(within(block).queryByText('Add your nationality in Profile')).not.toBeInTheDocument();
    expect(within(block).queryByRole('link')).not.toBeInTheDocument();
    expect(within(block).getByText(OFFICIAL_NOTE)).toBeInTheDocument();
  });

  it('marks only the missing part when the other parts are there', () => {
    render(<Harness card={{ ...baseCard, briefing: { ...briefing, advisory: null } }} />);

    const block = screen.getByRole('region', { name: 'Destination briefing' });
    expect(within(block).getAllByText(UNAVAILABLE)).toHaveLength(1);
    expect(within(block).getByText('No visa needed')).toBeInTheDocument();
    expect(within(block).getByRole('link', { name: 'Lantern Festival' })).toBeInTheDocument();
  });

  it('shows no briefing block and no pending line when the card has no briefing', () => {
    render(<Harness />);

    expect(screen.queryByRole('region', { name: 'Destination briefing' })).not.toBeInTheDocument();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
    expect(screen.queryByText('Preparing your destination briefing…')).not.toBeInTheDocument();
  });

  it('shows the pending line while the briefing is being prepared', () => {
    render(<Harness card={{ ...baseCard, briefingPending: true }} />);

    expect(screen.getByRole('status')).toHaveTextContent('Preparing your destination briefing…');
    expect(screen.queryByRole('region', { name: 'Destination briefing' })).not.toBeInTheDocument();
  });

  it('shows the briefing instead of the pending line once it has arrived', () => {
    render(<Harness card={{ ...baseCard, briefing, briefingPending: true }} />);

    expect(screen.getByRole('region', { name: 'Destination briefing' })).toBeInTheDocument();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });
});
