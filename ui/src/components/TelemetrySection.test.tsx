import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

const { get, put } = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn() }));

vi.mock('@/utils/api', () => ({
  api: { get, put },
  isOk: (r: { ok?: boolean }) => !!r?.ok,
  ApiError: class ApiError extends Error {
    constructor(message: string, readonly status?: number) {
      super(message);
    }
  },
}));

import { TelemetrySection } from './TelemetrySection';

const NEXT_PING = { schema_version: 1, version: '1.4.0', aws_region: 'eu-west-1', pipelines: 3 };
const SENT_BODY = JSON.stringify({ schema_version: 1, version: '1.4.0', pipelines: 2 });

function state(overrides: Record<string, unknown> = {}) {
  return {
    setting: 'enable',
    installation_id: '5f0c6a1e-2b7d-4c1a-9e3f-8a2b1c0d9e7f',
    last_ping: {
      sent_at: '2026-12-09T00:05:12.000Z',
      status: 202,
      answer: 'Accepted',
      outcome: 'delivered',
      body: SENT_BODY,
    },
    next_ping_at: '2026-12-10T00:00:00.000Z',
    next_ping: NEXT_PING,
    next_ping_error: null,
    link: 'https://polyris.example/telemetry',
    ...overrides,
  };
}

function answers(data: Record<string, unknown>) {
  get.mockResolvedValue({ ok: true, data });
}

function renderSection() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}><TelemetrySection /></QueryClientProvider>
  );
}

async function loaded() {
  return (await screen.findByLabelText('Send the daily ping')) as HTMLInputElement;
}

describe('TelemetrySection', () => {
  beforeEach(() => {
    get.mockReset();
    put.mockReset();
  });

  it('shows telemetry on: the switch, the id, the next ping and a delivered last ping', async () => {
    answers(state());
    renderSection();
    const toggle = await loaded();
    expect(toggle.checked).toBe(true);
    expect(get).toHaveBeenCalledWith('/telemetry');
    expect(screen.getByText('5f0c6a1e-2b7d-4c1a-9e3f-8a2b1c0d9e7f')).toBeInTheDocument();
    expect(screen.getByText('Not before 2026-12-10 00:00 UTC')).toBeInTheDocument();
    expect(screen.getByLabelText('Next ping').textContent).toBe(JSON.stringify(NEXT_PING, null, 2));
    expect(screen.getByText('2026-12-09 00:05 UTC')).toBeInTheDocument();
    expect(screen.getByText('Delivered')).toBeInTheDocument();
    expect(screen.getByText('HTTP 202')).toBeInTheDocument();
    expect(screen.getByText('Accepted')).toBeInTheDocument();
    expect(screen.getByLabelText('Last ping as sent').textContent)
      .toBe(JSON.stringify(JSON.parse(SENT_BODY), null, 2));
    expect(screen.queryByText(/Not set/)).toBeNull();
    const link = screen.getByRole('link', { name: /What we collect/ });
    expect(link.getAttribute('href')).toBe('https://polyris.example/telemetry');
    expect(link.getAttribute('target')).toBe('_blank');
    expect(link.getAttribute('rel')).toBe('noopener noreferrer');
  });

  it('shows telemetry off: no next ping time, but the ping it would send', async () => {
    answers(state({ setting: 'disable', next_ping_at: null }));
    renderSection();
    const toggle = await loaded();
    expect(toggle.checked).toBe(false);
    expect(screen.getByText('None: telemetry is off.')).toBeInTheDocument();
    expect(screen.getByLabelText('Next ping').textContent).toBe(JSON.stringify(NEXT_PING, null, 2));
    expect(screen.queryByText(/Not set/)).toBeNull();
  });

  it('says the next ping is unknown, not that telemetry is off, when its row cannot be read', async () => {
    answers(state({
      next_ping_at: null, next_ping: null, next_ping_error: 'RowError: enabled_at is not a UTC time',
    }));
    renderSection();
    const toggle = await loaded();
    expect(toggle.checked).toBe(true);
    expect(screen.getByText('Unknown: the time of the next ping could not be worked out.')).toBeInTheDocument();
    expect(screen.queryByText('None: telemetry is off.')).toBeNull();
    expect(screen.getByText(/RowError: enabled_at is not a UTC time/)).toBeInTheDocument();
  });

  it('shows a setting never made: off, the hint, no id and no ping yet', async () => {
    answers(state({ setting: null, installation_id: null, last_ping: null, next_ping_at: null }));
    renderSection();
    const toggle = await loaded();
    expect(toggle.checked).toBe(false);
    expect(screen.getByText('Not set: nothing is sent until you turn it on.')).toBeInTheDocument();
    expect(screen.getByText('Assigned when telemetry is first turned on.')).toBeInTheDocument();
    expect(screen.getByText('No ping sent yet.')).toBeInTheDocument();
  });

  it('names a refused ping and shows a body that is not JSON as it was sent', async () => {
    answers(state({
      last_ping: {
        sent_at: '2026-12-09T00:05:12.000Z', status: 400, answer: 'bad schema',
        outcome: 'refused', body: 'not-json{',
      },
    }));
    renderSection();
    await loaded();
    expect(screen.getByText('Refused by the receiver (a fault of the sender)')).toBeInTheDocument();
    expect(screen.getByText('HTTP 400')).toBeInTheDocument();
    expect(screen.getByText('bad schema')).toBeInTheDocument();
    expect(screen.getByLabelText('Last ping as sent').textContent).toBe('not-json{');
  });

  it('names a failed ping with no answer, and one that sent nothing', async () => {
    answers(state({
      last_ping: {
        sent_at: '2026-12-09T00:05:12.000Z', status: null, answer: 'Not sent: ClientError: boom',
        outcome: 'failed', body: '',
      },
    }));
    renderSection();
    await loaded();
    expect(screen.getByText('Not delivered; tried again the next UTC day')).toBeInTheDocument();
    expect(screen.getByText('No answer')).toBeInTheDocument();
    expect(screen.getByText('Not sent: ClientError: boom')).toBeInTheDocument();
    expect(screen.getByText('Nothing was sent.')).toBeInTheDocument();
    expect(screen.queryByLabelText('Last ping as sent')).toBeNull();
  });

  it('says why the next ping could not be built', async () => {
    answers(state({ next_ping: null, next_ping_error: 'ClientError: throttled' }));
    renderSection();
    await loaded();
    expect(screen.getByText('Could not build the next ping: ClientError: throttled')).toBeInTheDocument();
    expect(screen.queryByLabelText('Next ping')).toBeNull();
  });

  it('turns telemetry on with PUT enable and reads the answer back', async () => {
    answers(state({ setting: null, installation_id: null }));
    put.mockResolvedValue({ ok: true, data: state() });
    renderSection();
    const toggle = await loaded();
    answers(state());
    fireEvent.click(toggle);
    await waitFor(() => expect(put).toHaveBeenCalledWith('/telemetry', { setting: 'enable' }));
    await waitFor(() => expect((screen.getByLabelText('Send the daily ping') as HTMLInputElement).checked).toBe(true));
    expect(get).toHaveBeenCalledTimes(2);
    expect(screen.getByText('5f0c6a1e-2b7d-4c1a-9e3f-8a2b1c0d9e7f')).toBeInTheDocument();
  });

  it('turns telemetry off with PUT disable', async () => {
    answers(state());
    put.mockResolvedValue({ ok: true, data: state({ setting: 'disable', next_ping_at: null }) });
    renderSection();
    const toggle = await loaded();
    answers(state({ setting: 'disable', next_ping_at: null }));
    fireEvent.click(toggle);
    await waitFor(() => expect(put).toHaveBeenCalledWith('/telemetry', { setting: 'disable' }));
    await waitFor(() => expect(screen.getByText('None: telemetry is off.')).toBeInTheDocument());
    expect((screen.getByLabelText('Send the daily ping') as HTMLInputElement).checked).toBe(false);
  });

  it('says a refused save could not be saved and keeps the setting it read', async () => {
    answers(state());
    put.mockResolvedValue({ ok: false, error: 'Forbidden', status: 403 });
    renderSection();
    const toggle = await loaded();
    fireEvent.click(toggle);
    expect(await screen.findByText('Could not save. Please try again.')).toBeInTheDocument();
    expect((screen.getByLabelText('Send the daily ping') as HTMLInputElement).checked).toBe(true);
  });

  it('shows an error, never a made-up setting, when the read fails', async () => {
    get.mockResolvedValue({ ok: false, error: 'Internal error', status: 500 });
    renderSection();
    expect(await screen.findByText('Could not load the telemetry settings.')).toBeInTheDocument();
    expect(screen.queryByLabelText('Send the daily ping')).toBeNull();
    expect(screen.queryByText(/None: telemetry is off/)).toBeNull();
    expect(screen.queryByRole('link', { name: /What we collect/ })).toBeNull();
  });

  it('retries a failed read', async () => {
    get.mockResolvedValueOnce({ ok: false, error: 'Internal error', status: 500 });
    renderSection();
    await screen.findByText('Could not load the telemetry settings.');
    answers(state());
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect((await loaded()).checked).toBe(true);
  });
});
