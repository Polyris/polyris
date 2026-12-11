/**
 * Tests for `formatDateTime` (v0.75.6).
 *
 * Banner and Latest Execution cards previously showed `formatTime` output
 * ("21:29:43") with no date context — visually indistinguishable from
 * "this happened a moment ago" when the event was actually yesterday.
 * `formatDateTime` makes the date explicit while staying readable.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { formatDateTime, shownTaskStatus } from './formatters';

// "Now" is fixed so "Today"/"Yesterday" branches are deterministic.
const NOW = new Date('2026-05-08T14:00:00Z');

beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(NOW);
});

afterEach(() => {
    vi.useRealTimers();
});


describe('formatDateTime', () => {
    it('returns "-" for null', () => {
        expect(formatDateTime(null)).toBe('-');
    });

    it('returns "-" for undefined', () => {
        expect(formatDateTime(undefined)).toBe('-');
    });

    it('returns "-" for empty string', () => {
        expect(formatDateTime('')).toBe('-');
    });

    it('returns "-" for invalid date strings', () => {
        expect(formatDateTime('not a date')).toBe('-');
    });

    it('shows "Today at HH:MM:SS" for events on the current day', () => {
        // "Now" is set to UTC; jsdom uses the host TZ for `toLocaleTimeString`,
        // so we assert the prefix and the structure rather than exact time
        // (the host TZ in CI may be UTC, in dev maybe local — both pass).
        const result = formatDateTime('2026-05-08T13:00:00Z');
        expect(result).toMatch(/^Today at \d{2}:\d{2}:\d{2}$/);
    });

    it('shows "Yesterday at HH:MM:SS" for events on the previous day', () => {
        const result = formatDateTime('2026-05-07T21:29:43Z');
        expect(result).toMatch(/^Yesterday at \d{2}:\d{2}:\d{2}$/);
    });

    it('shows "Mon D at HH:MM:SS" for events earlier this year', () => {
        const result = formatDateTime('2026-03-15T10:00:00Z');
        // "Mar 15 at 10:00:00" — month name + day, no year because same year as NOW.
        expect(result).toMatch(/^Mar 15 at \d{2}:\d{2}:\d{2}$/);
    });

    it('shows "Mon D, YYYY at HH:MM:SS" for events in different years', () => {
        const result = formatDateTime('2024-12-01T08:30:00Z');
        // "Dec 1, 2024 at 08:30:00" — full date including year.
        expect(result).toMatch(/^Dec 1, 2024 at \d{2}:\d{2}:\d{2}$/);
    });

    it('disambiguates yesterday from earlier in the same week', () => {
        // 5 days ago — should NOT be "Yesterday".
        const fiveDaysAgo = formatDateTime('2026-05-03T12:00:00Z');
        expect(fiveDaysAgo).not.toMatch(/Yesterday/);
        expect(fiveDaysAgo).not.toMatch(/Today/);
        expect(fiveDaysAgo).toMatch(/^May 3 at /);
    });
});

// ────────────────────────────────────────────────────────────────────────────
// formatUser (v0.78.2) — "unknown" / null / empty all collapse to em-dash.
// Real usernames pass through.
// ────────────────────────────────────────────────────────────────────────────

import { formatUser, formatRelativeTime } from './formatters';

describe('formatUser', () => {
    it('returns em-dash for null/undefined', () => {
        expect(formatUser(null)).toBe('—');
        expect(formatUser(undefined)).toBe('—');
    });

    it('returns em-dash for empty / whitespace strings', () => {
        expect(formatUser('')).toBe('—');
        expect(formatUser('   ')).toBe('—');
    });

    it('returns em-dash for literal "unknown" (any case)', () => {
        expect(formatUser('unknown')).toBe('—');
        expect(formatUser('UNKNOWN')).toBe('—');
        expect(formatUser('Unknown')).toBe('—');
    });

    it('passes real usernames through, trimmed', () => {
        expect(formatUser('mike@x.com')).toBe('mike@x.com');
        expect(formatUser('  mike@x.com  ')).toBe('mike@x.com');
    });
});

// ────────────────────────────────────────────────────────────────────────────
// formatRelativeTime (v0.78.2) — compact "Nm ago" / "Nh ago" / ISO date.
// Note: tests use a frozen Date.now() via vi.useFakeTimers() to be stable.
// ────────────────────────────────────────────────────────────────────────────

describe('formatRelativeTime', () => {
    beforeEach(() => {
        vi.useFakeTimers();
        // Fixed reference: 2026-05-27 12:00:00 UTC
        vi.setSystemTime(new Date('2026-05-27T12:00:00Z'));
    });
    afterEach(() => {
        vi.useRealTimers();
    });

    it('returns em-dash for null/undefined', () => {
        expect(formatRelativeTime(null)).toBe('—');
        expect(formatRelativeTime(undefined)).toBe('—');
    });

    it('returns em-dash for unparseable input', () => {
        expect(formatRelativeTime('not-a-date')).toBe('—');
    });

    it('< 60s ago → "just now"', () => {
        expect(formatRelativeTime('2026-05-27T11:59:30Z')).toBe('just now');
    });

    it('< 60min ago → "Nm ago"', () => {
        expect(formatRelativeTime('2026-05-27T11:55:00Z')).toBe('5m ago');
        expect(formatRelativeTime('2026-05-27T11:01:00Z')).toBe('59m ago');
    });

    it('< 24h ago → "Nh ago"', () => {
        expect(formatRelativeTime('2026-05-27T09:00:00Z')).toBe('3h ago');
    });

    it('< 7d ago → "Nd ago"', () => {
        expect(formatRelativeTime('2026-05-25T12:00:00Z')).toBe('2d ago');
    });

    it('≥ 7d ago → ISO date', () => {
        expect(formatRelativeTime('2026-04-15T12:00:00Z')).toBe('2026-04-15');
    });

    it('future timestamps clamp to "just now"', () => {
        expect(formatRelativeTime('2026-05-28T12:00:00Z')).toBe('just now');
    });
});

import { formatSchedule, formatFreshnessWindow, formatFreshnessWindowLong, SCHEDULE_PRESET_LABELS } from './formatters';
import { SCHEDULE_PRESETS } from '../generated/enums';

describe('formatSchedule', () => {
    it('returns "manual" for empty / missing schedule (on-demand pipelines)', () => {
        expect(formatSchedule('')).toBe('manual');
        expect(formatSchedule(undefined)).toBe('manual');
        expect(formatSchedule(null)).toBe('manual');
    });

    it.each([
        ['@hourly', 'hourly'], ['@daily', 'daily'], ['@weekly', 'weekly'],
        ['@monthly', 'monthly'], ['@yearly', 'yearly'], ['@annually', 'yearly'],
    ])('shows the preset %s as %j', (preset, label) => {
        expect(formatSchedule(preset)).toBe(label);
    });

    it('shows @once as "manual": it has no schedule, as an empty one', () => {
        expect(formatSchedule('@once')).toBe(formatSchedule(''));
    });

    it('has a word for every SDK schedule preset, and for nothing else (generated SCHEDULE_PRESETS)', () => {
        expect(SCHEDULE_PRESETS.length).toBeGreaterThan(0);
        expect(Object.keys(SCHEDULE_PRESET_LABELS).sort()).toEqual([...SCHEDULE_PRESETS].sort());
    });

    it('formats rate expressions', () => {
        expect(formatSchedule('rate(6 hours)')).toBe('every 6h');
        expect(formatSchedule('rate(1 minute)')).toBe('every 1min');
    });

    it('formats cron expressions', () => {
        expect(formatSchedule('cron(0 9 * * ? *)')).toBe('daily @ 09:00');
        expect(formatSchedule('cron(30 14 ? * MON *)')).toBe('Mon @ 14:30');
        expect(formatSchedule('cron(0 9 ? * MON-FRI *)')).toBe('Mon-Fri @ 09:00');
        expect(formatSchedule('cron(0 9 ? * MON,THU *)')).toBe('Mon,Thu @ 09:00');
    });

    it.each([
        'cron(0 8 1 * ? *)',       // the 1st of a month read "daily @ 08:00"
        'cron(0 8 * 12 ? *)',
        'cron(0 8 * * ? 2027)',
        'cron(0 8 ? * 2-6 *)',
        'cron(0/15 * * * ? *)',
    ])('keeps %s as written: a few words would hide when it runs', (schedule) => {
        expect(formatSchedule(schedule)).toBe(schedule);
    });

    it('keeps an unrecognised schedule as written', () => {
        expect(formatSchedule('some-very-long-custom-expression-here')).toBe('some-very-long-custom-expression-here');
    });

    it('still returns "manual" for a genuinely manual pipeline (no asset_schedule either)', () => {
        expect(formatSchedule('', null)).toBe('manual');
        expect(formatSchedule('', undefined)).toBe('manual');
        expect(formatSchedule(undefined, null)).toBe('manual');
    });

    it('shows the trigger asset for an asset-triggered pipeline instead of "Manual"', () => {
        // This is the exact shape reported as a bug: an asset-triggered
        // pipeline's `schedule` field is empty, which previously fell
        // through to "Manual" — indistinguishable from a truly manual one.
        // "on" keeps an asset's name from reading as a path.
        expect(formatSchedule('', { operator: 'AND', assets: ['clean/orders'] }))
            .toBe('on clean/orders');
    });

    it('counts several assets in a row, and names them all with "&" for AND and "|" for OR in full', () => {
        expect(formatSchedule('', { operator: 'AND', assets: ['sales', 'inventory'] })).toBe('on 2 assets');
        expect(formatSchedule('', { operator: 'AND', assets: ['sales', 'inventory'] }, { full: true }))
            .toBe('on sales & inventory');
        expect(formatSchedule('', { operator: 'OR', assets: ['sales', 'inventory'] }, { full: true }))
            .toBe('on sales | inventory');
    });

    it('names an asset with a condition, and counts and nests groups, as the SDK writes them', () => {
        // polyris/assets.py to_dict: a plain asset is its name; a.within(hours=1) is an object.
        expect(formatSchedule('', { operator: 'AND', assets: [{ asset_name: 'orders', freshness_hours: 1 }] }))
            .toBe('on orders');
        const nested = { operator: 'OR' as const, assets: [{ operator: 'AND' as const, assets: ['a', 'b'] }, 'c'] };
        expect(formatSchedule('', nested)).toBe('on 3 assets');
        expect(formatSchedule('', nested, { full: true })).toBe('on (a & b) | c');
    });

    it('never cuts text itself: a narrow column cuts it once, with CSS', () => {
        expect(formatSchedule('', { operator: 'AND', assets: ['some/very/long/asset/name/here'] }))
            .toBe('on some/very/long/asset/name/here');
        expect(formatSchedule('at(2026-12-01T09:00:00)')).toBe('at(2026-12-01T09:00:00)');
    });

    it('ignores asset_schedule entirely when schedule is already a real cron/rate', () => {
        // A time-based pipeline should never show an asset label even if
        // asset_schedule were somehow present — schedule takes priority.
        expect(formatSchedule('rate(6 hours)', { operator: 'AND', assets: ['clean/orders'] }))
            .toBe('every 6h');
    });
});

describe('formatFreshnessWindow', () => {
    it('formats the exact repeating decimal that prompted this — 2 minutes', () => {
        // Asset.within(minutes=2) produces freshness_hours = 0.0333333333333333 —
        // this must not be shown raw.
        expect(formatFreshnessWindow(2 / 60)).toBe('2m');
    });

    it('formats whole hours without a decimal', () => {
        expect(formatFreshnessWindow(12)).toBe('12h');
        expect(formatFreshnessWindow(1)).toBe('1h');
    });

    it('formats a fractional-hour value that is not exactly on a minute boundary', () => {
        expect(formatFreshnessWindow(1.5)).toBe('1.5h');
    });

    it('formats whole multiples of 24h as days, including exactly 24', () => {
        expect(formatFreshnessWindow(48)).toBe('2d');
        expect(formatFreshnessWindow(24)).toBe('1d');
    });

    it('formats sub-hour values as minutes', () => {
        expect(formatFreshnessWindow(0.5)).toBe('30m');
    });
});

describe('formatFreshnessWindowLong', () => {
    it('pluralizes correctly at each boundary', () => {
        expect(formatFreshnessWindowLong(2 / 60)).toBe('2 minutes');
        expect(formatFreshnessWindowLong(1 / 60)).toBe('1 minute');
        expect(formatFreshnessWindowLong(1)).toBe('1 hour');
        expect(formatFreshnessWindowLong(12)).toBe('12 hours');
        expect(formatFreshnessWindowLong(24)).toBe('1 day');
        expect(formatFreshnessWindowLong(48)).toBe('2 days');
    });
});


import { formatWaitForEntry } from './formatters';
import { getWaitingReason } from './constants';

// wait_for=[a | b] exactly as a live pipeline-tokens row stored it (polyris-cr7-dev, 2026-11-14).
const LIVE_OR_GROUP = "[{\"operator\":\"OR\",\"assets\":[{\"asset_name\":\"smoke/a\",\"freshness_hours\":null},{\"asset_name\":\"smoke/b\",\"freshness_hours\":null}]}]";

describe('formatWaitForEntry', () => {
    it('names a plain asset', () => {
        expect(formatWaitForEntry({ asset_name: 'orders', freshness_hours: 24 })).toBe('orders');
    });

    it('joins an OR group with | and an AND group with &', () => {
        const [group] = JSON.parse(LIVE_OR_GROUP);
        expect(formatWaitForEntry(group)).toBe('smoke/a | smoke/b');
        expect(formatWaitForEntry({ operator: 'AND', assets: [{ asset_name: 'a' }, { asset_name: 'b' }] })).toBe('a & b');
    });

    it('parenthesises a nested group', () => {
        const entry = { operator: 'OR' as const, assets: [{ asset_name: 'a' }, { operator: 'AND' as const, assets: [{ asset_name: 'b' }, { asset_name: 'c' }] }] };
        expect(formatWaitForEntry(entry)).toBe('a | (b & c)');
    });

    it('gives an empty label to an entry without a name', () => {
        expect(formatWaitForEntry({})).toBe('');
    });
});

describe('getWaitingReason with a wait_for group', () => {
    it('names the group\'s assets', () => {
        expect(getWaitingReason({ status: 'waiting', wait_for: LIVE_OR_GROUP })).toBe('Waiting for assets: smoke/a | smoke/b');
    });
});

// ────────────────────────────────────────────────────────────────────────────
// formatAgo — the System status panel's own relative times. formatAgo
// keeps the tiers of the backend's ago(), which writes the findings' texts.
// ────────────────────────────────────────────────────────────────────────────

import { formatAgo } from './formatters';

describe('formatAgo', () => {
    const now = Date.parse('2026-11-14T12:00:00Z');

    it('counts minutes under 120 minutes', () => {
        expect(formatAgo('2026-11-14T11:59:30Z', now)).toBe('0 min ago');
        expect(formatAgo('2026-11-14T11:38:00Z', now)).toBe('22 min ago');
        expect(formatAgo('2026-11-14T10:00:01Z', now)).toBe('119 min ago');
    });

    it('counts hours under 48 hours', () => {
        expect(formatAgo('2026-11-14T10:00:00Z', now)).toBe('2 h ago');
        expect(formatAgo('2026-11-12T12:00:01Z', now)).toBe('47 h ago');
    });

    it('counts whole days from 48 hours', () => {
        expect(formatAgo('2026-11-12T12:00:00Z', now)).toBe('2 days ago');
        expect(formatAgo('2026-11-09T11:00:00Z', now)).toBe('5 days ago');
    });

    it('reads a future time (clock skew) as 0 min ago', () => {
        expect(formatAgo('2026-11-14T12:05:00Z', now)).toBe('0 min ago');
    });

    it('is null for a missing or unparseable time', () => {
        expect(formatAgo(null, now)).toBeNull();
        expect(formatAgo(undefined, now)).toBeNull();
        expect(formatAgo('', now)).toBeNull();
        expect(formatAgo('not-a-date', now)).toBeNull();
    });

    it('measures from the current time by default', () => {
        // The file's fake clock stands at 2026-05-08T14:00:00Z.
        expect(formatAgo('2026-05-08T13:15:00Z')).toBe('45 min ago');
    });
});

// formatDecisionDeadline — when an open decision request fails on its own (ADR #137 §6).
import { formatDecisionDeadline } from './formatters';

describe('formatDecisionDeadline', () => {
    const now = Date.parse('2026-11-22T12:00:00Z');
    it.each([
        ['2026-11-22T12:45:00Z', 'fails in 45 min'],
        ['2026-11-22T16:00:00Z', 'fails in 4 h'],
        ['2026-11-26T12:00:00Z', 'fails in 4 days'],
        ['2026-11-22T11:59:00Z', 'deadline passed'],
    ])('%s → %s', (deadline, expected) => {
        expect(formatDecisionDeadline(deadline, now)).toBe(expected);
    });

    it('names no deadline while the run is paused', () => {
        expect(formatDecisionDeadline(null, now)).toBe('no deadline while paused');
        expect(formatDecisionDeadline('not a time', now)).toBe('no deadline while paused');
    });
});

describe('shownTaskStatus', () => {
    it('shows a row by its status, and one that names none as waiting', () => {
        expect(shownTaskStatus({ status: 'running' })).toBe('running');
        expect(shownTaskStatus({ status: null })).toBe('waiting');
    });
});
