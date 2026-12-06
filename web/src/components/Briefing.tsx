import BadgeRounded from '@mui/icons-material/BadgeRounded';
import TheaterComedyRounded from '@mui/icons-material/TheaterComedyRounded';
import WarningAmberRounded from '@mui/icons-material/WarningAmberRounded';
import { Box, Link, Stack, Typography } from '@mui/material';
import type { ReactNode } from 'react';
import type {
  Advisory,
  Briefing as BriefingData,
  BriefingEvent,
  Visa,
  VisaNeed,
} from '../api/schemas';

const VISA_LABELS: Record<VisaNeed, string> = {
  none: 'No visa needed',
  evisa: 'eVisa or ETA needed',
  on_arrival: 'Visa on arrival',
  required: 'Visa required',
  unknown: 'Visa rule unclear',
};

type PartHeadingProps = { icon: ReactNode; children: ReactNode };

function PartHeading({ icon, children }: PartHeadingProps) {
  return (
    <Stack direction="row" sx={{ alignItems: 'center', gap: 1, color: 'primary.main' }}>
      <Box aria-hidden sx={{ display: 'flex' }}>
        {icon}
      </Box>
      <Typography variant="subtitle2" component="h5" sx={{ color: 'text.primary' }}>
        {children}
      </Typography>
    </Stack>
  );
}

type ExternalLinkProps = { href: string; children: ReactNode };

function ExternalLink({ href, children }: ExternalLinkProps) {
  return (
    <Link href={href} target="_blank" rel="noopener noreferrer" underline="always" variant="body2">
      {children}
    </Link>
  );
}

function LinkList({ links }: { links: Visa['links'] }) {
  if (links.length === 0) {
    return null;
  }
  return (
    <Box component="ul" sx={{ my: 0.5, pl: 2.5 }}>
      {links.map((link) => (
        <li key={link.url}>
          <ExternalLink href={link.url}>{link.title}</ExternalLink>
        </li>
      ))}
    </Box>
  );
}

function Unavailable() {
  return (
    <Typography variant="body2" color="text.secondary">
      Not available right now.
    </Typography>
  );
}

type VisaPartProps = { visa: Visa | null; needsNationality: boolean };

function VisaPart({ visa, needsNationality }: VisaPartProps) {
  return (
    <Box>
      <PartHeading icon={<BadgeRounded fontSize="small" />}>Visa</PartHeading>
      {visa && (
        <>
          <Typography variant="body2" sx={{ fontWeight: 600 }}>
            {VISA_LABELS[visa.need]}
          </Typography>
          <Typography variant="body2" color="text.secondary">
            {`Passport: ${visa.passport}`}
          </Typography>
          <Typography variant="body2">{visa.summary}</Typography>
          <LinkList links={visa.links} />
        </>
      )}
      {needsNationality && <Typography variant="body2">Add your nationality in Profile</Typography>}
      {!visa && !needsNationality && <Unavailable />}
    </Box>
  );
}

function AdvisoryPart({ advisory }: { advisory: Advisory | null }) {
  return (
    <Box>
      <PartHeading icon={<WarningAmberRounded fontSize="small" />}>Travel advisory</PartHeading>
      {advisory ? (
        <>
          <Typography variant="body2" color="text.secondary">
            {`Issued by ${advisory.issuer}`}
          </Typography>
          <Typography variant="body2">{advisory.summary}</Typography>
          <LinkList links={advisory.links} />
        </>
      ) : (
        <Unavailable />
      )}
    </Box>
  );
}

function EventRow({ event }: { event: BriefingEvent }) {
  return (
    <li>
      <Stack direction="row" sx={{ alignItems: 'baseline', columnGap: 1, flexWrap: 'wrap' }}>
        <ExternalLink href={event.url}>{event.name}</ExternalLink>
        <Typography variant="caption" component="span" color="text.secondary">
          {event.date}
        </Typography>
        {event.place !== '' && (
          <Typography variant="caption" component="span" color="text.secondary">
            {event.place}
          </Typography>
        )}
      </Stack>
    </li>
  );
}

function EventsPart({ events }: { events: BriefingEvent[] }) {
  return (
    <Box>
      <PartHeading icon={<TheaterComedyRounded fontSize="small" />}>Events</PartHeading>
      {events.length > 0 ? (
        <Box component="ul" sx={{ my: 0.5, pl: 2.5 }}>
          {events.map((event) => (
            <EventRow key={`${event.date}|${event.name}|${event.url}`} event={event} />
          ))}
        </Box>
      ) : (
        <Unavailable />
      )}
    </Box>
  );
}

type BriefingProps = { briefing: BriefingData };

export function Briefing({ briefing }: BriefingProps) {
  return (
    <Box
      component="section"
      aria-label="Destination briefing"
      sx={{ pt: 2, borderTop: 1, borderColor: 'divider' }}
    >
      <Typography variant="subtitle2" component="h4">
        Destination briefing
      </Typography>
      <Stack spacing={1.5} sx={{ mt: 1 }}>
        <VisaPart visa={briefing.visa} needsNationality={briefing.needsNationality} />
        <AdvisoryPart advisory={briefing.advisory} />
        <EventsPart events={briefing.events} />
      </Stack>
      <Typography variant="caption" component="p" color="text.secondary" sx={{ mt: 1.5 }}>
        Not official advice — check official sources
      </Typography>
    </Box>
  );
}
