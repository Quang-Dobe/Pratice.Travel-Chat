import {
  Alert,
  Avatar,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  Stack,
  Switch,
  TextField,
  Typography,
} from '@mui/material';
import { useEffect, useState } from 'react';
import { useRevalidator } from 'react-router';
import {
  ApiError,
  clearStarters,
  getProfile,
  getStarters,
  saveProfile,
  setStarters,
} from '../api/api';
import type { Me, Profile } from '../api/schemas';
import { initials } from './initials';

type ProfileDialogProps = {
  me: Me;
  open: boolean;
  onClose: () => void;
};

type Feedback = { severity: 'error' | 'success'; text: string };

const CLEARED_NOTE = 'Suggestion history cleared.';
const SAVED_NOTE = 'Profile saved.';
const DELETED_NOTE = 'Profile deleted.';
const TOO_LONG_NOTE = 'Each field can hold at most 100 characters.';
const MAX_FIELD_LENGTH = 100;
const UNPROCESSABLE = 422;

const EMPTY_PROFILE: Profile = {
  nationality: null,
  secondPassport: null,
  homeCity: null,
  language: null,
};

const PROFILE_FIELDS: ReadonlyArray<{ key: keyof Profile; label: string }> = [
  { key: 'nationality', label: 'Nationality' },
  { key: 'secondPassport', label: 'Second passport' },
  { key: 'homeCity', label: 'Home city or airport' },
  { key: 'language', label: 'Preferred language' },
];

function messageOf(error: unknown, fallback: string) {
  return error instanceof Error && error.message ? error.message : fallback;
}

function profileMessageOf(error: unknown, fallback: string) {
  return error instanceof ApiError && error.status === UNPROCESSABLE
    ? TOO_LONG_NOTE
    : messageOf(error, fallback);
}

export function ProfileDialog({ me, open, onClose }: ProfileDialogProps) {
  const revalidator = useRevalidator();
  const [enabled, setEnabled] = useState<boolean | null>(null);
  const [profile, setProfile] = useState<Profile | null>(null);
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState<Feedback | null>(null);

  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    setEnabled(null);
    setProfile(null);
    setFeedback(null);
    getStarters(controller.signal)
      .then((starters) => setEnabled(starters.enabled))
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        setFeedback({
          severity: 'error',
          text: messageOf(error, 'Could not load suggestion settings.'),
        });
      });
    getProfile(controller.signal)
      .then(setProfile)
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        setFeedback({
          severity: 'error',
          text: messageOf(error, 'Could not load your profile.'),
        });
      });
    return () => controller.abort();
  }, [open]);

  async function toggle(next: boolean) {
    setBusy(true);
    setFeedback(null);
    try {
      setEnabled(await setStarters(next));
      revalidator.revalidate();
    } catch (error) {
      setFeedback({
        severity: 'error',
        text: messageOf(error, 'Could not update suggestion settings.'),
      });
    } finally {
      setBusy(false);
    }
  }

  async function clear() {
    setBusy(true);
    setFeedback(null);
    try {
      await clearStarters();
      setFeedback({ severity: 'success', text: CLEARED_NOTE });
      revalidator.revalidate();
    } catch (error) {
      setFeedback({
        severity: 'error',
        text: messageOf(error, 'Could not clear suggestion history.'),
      });
    } finally {
      setBusy(false);
    }
  }

  function edit(key: keyof Profile, value: string) {
    setProfile((current) => (current ? { ...current, [key]: value } : current));
  }

  async function store(next: Profile, note: string, failure: string) {
    setBusy(true);
    setFeedback(null);
    try {
      setProfile(await saveProfile(next));
      setFeedback({ severity: 'success', text: note });
    } catch (error) {
      setFeedback({ severity: 'error', text: profileMessageOf(error, failure) });
    } finally {
      setBusy(false);
    }
  }

  async function save() {
    if (!profile) return;
    await store(profile, SAVED_NOTE, 'Could not save your profile.');
  }

  async function remove() {
    await store(EMPTY_PROFILE, DELETED_NOTE, 'Could not delete your profile.');
  }

  const profileLocked = profile === null || busy;

  return (
    <Dialog
      open={open}
      onClose={onClose}
      fullWidth
      maxWidth="xs"
      slotProps={{ paper: { sx: { borderRadius: 4 } } }}
    >
      <DialogTitle>Profile</DialogTitle>
      <DialogContent>
        <Stack direction="row" spacing={2} sx={{ alignItems: 'center' }}>
          <Avatar sx={{ width: 56, height: 56, bgcolor: 'primary.main', fontSize: 22 }}>
            {initials(me.name)}
          </Avatar>
          <Stack sx={{ minWidth: 0 }}>
            <Typography variant="subtitle1" sx={{ fontWeight: 600 }} noWrap>
              {me.name}
            </Typography>
            <Typography color="text.secondary" noWrap>
              {me.email}
            </Typography>
          </Stack>
        </Stack>
        <Stack spacing={1.5} sx={{ mt: 3, alignItems: 'flex-start' }}>
          <FormControlLabel
            control={
              <Switch
                checked={enabled ?? false}
                disabled={enabled === null || busy}
                onChange={(event) => void toggle(event.target.checked)}
              />
            }
            label="Suggestions from my past trips"
          />
          <Button variant="outlined" size="small" disabled={busy} onClick={() => void clear()}>
            Clear suggestion history
          </Button>
          <Stack
            component="form"
            noValidate
            spacing={2}
            sx={{ alignSelf: 'stretch', pt: 1 }}
            onSubmit={(event) => {
              event.preventDefault();
              void save();
            }}
          >
            {PROFILE_FIELDS.map(({ key, label }) => (
              <TextField
                key={key}
                label={label}
                size="small"
                fullWidth
                value={profile?.[key] ?? ''}
                disabled={profileLocked}
                onChange={(event) => edit(key, event.target.value)}
                slotProps={{ htmlInput: { maxLength: MAX_FIELD_LENGTH } }}
              />
            ))}
            <Stack direction="row" spacing={1}>
              <Button type="submit" variant="contained" size="small" disabled={profileLocked}>
                Save
              </Button>
              <Button
                variant="outlined"
                color="error"
                size="small"
                disabled={profileLocked}
                onClick={() => void remove()}
              >
                Delete profile
              </Button>
            </Stack>
          </Stack>
          {feedback && (
            <Alert severity={feedback.severity} sx={{ alignSelf: 'stretch' }}>
              {feedback.text}
            </Alert>
          )}
        </Stack>
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button onClick={onClose}>Close</Button>
      </DialogActions>
    </Dialog>
  );
}
