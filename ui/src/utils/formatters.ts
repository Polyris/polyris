import type { AssetScheduleInfo, AssetScheduleMember, WaitForEntry, WaitForGroup } from '@/types';
import { SCHEDULE_PRESETS } from '@/generated/enums';
import type { SchedulePreset } from '@/generated/enums';

// Format duration in human readable format
export const formatDuration = (ms: number | null | undefined): string => {
    if (!ms && ms !== 0) return '-';
    const s = Math.floor(ms / 1000);
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    if (m < 60) return `${m}m ${s % 60}s`;
    const h = Math.floor(m / 60);
    return `${h}h ${m % 60}m`;
};

// Format time as HH:MM:SS
export const formatTime = (iso: string | null | undefined): string => {
    if (!iso) return '-';
    try {
        const d = new Date(iso);
        return d.toLocaleTimeString('en-US', { hour12: false });
    } catch {
        return '-';
    }
};


/**
 * Format a timestamp as a date-aware string. Use this anywhere a user
 * needs to know *when* something happened, including across days. Unlike
 * `formatTime` (HH:MM:SS only), this disambiguates:
 *
 *   - Same calendar day  → "Today at 21:29:43"
 *   - Yesterday          → "Yesterday at 21:29:43"
 *   - This year          → "May 7 at 21:29:43"
 *   - Other years        → "May 7, 2025 at 21:29:43"
 *
 * Banner and "Latest Execution" cards on the Asset Detail page used
 * `formatTime` and showed e.g. "21:29:43" with no date — visually
 * indistinguishable from "this happened a minute ago" when the event
 * was actually yesterday. This helper makes the date explicit without
 * the verbosity of full ISO format.
 */
export const formatDateTime = (iso: string | null | undefined): string => {
    if (!iso) return '-';
    try {
        const d = new Date(iso);
        if (isNaN(d.getTime())) return '-';

        const now = new Date();
        const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
        const yesterday = new Date(today);
        yesterday.setDate(today.getDate() - 1);
        const eventDay = new Date(d.getFullYear(), d.getMonth(), d.getDate());

        const time = d.toLocaleTimeString('en-US', { hour12: false });

        if (eventDay.getTime() === today.getTime()) {
            return `Today at ${time}`;
        }
        if (eventDay.getTime() === yesterday.getTime()) {
            return `Yesterday at ${time}`;
        }
        const sameYear = d.getFullYear() === now.getFullYear();
        const datePart = d.toLocaleDateString('en-US', sameYear
            ? { month: 'short', day: 'numeric' }
            : { month: 'short', day: 'numeric', year: 'numeric' }
        );
        return `${datePart} at ${time}`;
    } catch {
        return '-';
    }
};

// Format countdown from wait_until timestamp or seconds
export const formatCountdown = (input: number | string | null | undefined): string | null => {
    if (!input && input !== 0) return null;
    
    let seconds: number;
    
    // If input is a number, treat as seconds
    if (typeof input === 'number') {
        seconds = input;
    } else {
        // If input is a string/timestamp, calculate remaining time
        try {
            const target = new Date(input).getTime();
            const now = Date.now();
            const diff = target - now;
            if (diff <= 0) return '0s';
            seconds = Math.floor(diff / 1000);
        } catch {
            return null;
        }
    }
    
    if (seconds <= 0) return '0s';
    if (seconds < 60) return `${seconds}s`;
    const m = Math.floor(seconds / 60);
    if (m < 60) return `${m}m ${seconds % 60}s`;
    const h = Math.floor(m / 60);
    return `${h}h ${m % 60}m`;
};

// Convert date to YYYY-MM-DD string
export const toDateString = (date: Date): string => {
    if (!date) return '';
    const y = date.getFullYear();
    const m = String(date.getMonth() + 1).padStart(2, '0');
    const d = String(date.getDate()).padStart(2, '0');
    return `${y}-${m}-${d}`;
};

// Format ISO date for display
export const formatDate = (iso: string | null | undefined): string => {
    if (!iso) return '-';
    try {
        const d = new Date(iso);
        return d.toLocaleString('en-US', {
            month: 'short',
            day: 'numeric',
            hour: '2-digit',
            minute: '2-digit',
            hour12: false
        });
    } catch {
        return '-';
    }
};

// Format ISO date for event history — includes seconds for precision
export const formatEventTime = (iso: string | null | undefined): string => {
    if (!iso) return '-';
    try {
        const d = new Date(iso);
        return d.toLocaleString('en-US', {
            month: 'short',
            day: 'numeric',
            hour: '2-digit',
            minute: '2-digit',
            second: '2-digit',
            hour12: false
        });
    } catch {
        return '-';
    }
};

// Build AWS Console URL for Step Functions execution
export const buildAwsConsoleUrl = (arn: string | null | undefined): string => {
    if (!arn) return '#';
    const parts = arn.split(':');
    if (parts.length < 7) return '#';
    const region = parts[3];
    return `https://${region}.console.aws.amazon.com/states/home?region=${region}#/v2/executions/details/${encodeURIComponent(arn)}`;
};

/** Extract message from unknown catch value (avoids `as Error` assertions) */
export const getErrorMessage = (err: unknown): string =>
    err instanceof Error ? err.message : String(err);

/** Extract readable message from API response error (shows detail if present) */
export const getApiErrorMessage = (result: { error?: string; detail?: string }): string => {
    if (!result.error) return 'Unknown error';
    return result.detail ? `${result.error}: ${result.detail}` : result.error;
};

/** Type-safe string array extraction (for API fields like tags) */
export const asStringArray = (value: unknown): string[] =>
    Array.isArray(value) ? value.filter((v): v is string => typeof v === 'string') : [];

/** Type-safe Record extraction */
export const asRecord = <V = unknown>(value: unknown): Record<string, V> =>
    (value && typeof value === 'object' && !Array.isArray(value)) ? value as Record<string, V> : {};

/** Type-safe click-outside handler */
export const onClickOutside = (
    ref: React.RefObject<HTMLElement | null>,
    handler: () => void
): { add: () => void; remove: () => void } => {
    const listener = (e: MouseEvent) => {
        if (ref.current && !ref.current.contains(e.target as Node)) handler();
    };
    return {
        add: () => document.addEventListener('mousedown', listener),
        remove: () => document.removeEventListener('mousedown', listener),
    };
};

/**
 * formatUser — normalize a "started_by" / "owner" field for UI display.
 *
 * Backends sometimes return the literal string "unknown" instead of null
 * when auth context is missing (e.g. a Step Function-initiated backfill
 * has no human caller). Showing the word "unknown" in the UI suggests
 * something failed; an em-dash is the correct UX signal for "no value".
 *
 * Empty strings and whitespace-only also collapse to '—'.
 *
 * @example
 * formatUser(null)         // '—'
 * formatUser('unknown')    // '—'
 * formatUser('')           // '—'
 * formatUser('  ')         // '—'
 * formatUser('mike@x.com') // 'mike@x.com'
 */
export const formatUser = (value: string | null | undefined): string => {
    if (!value) return '—';
    const trimmed = value.trim();
    if (!trimmed) return '—';
    if (trimmed.toLowerCase() === 'unknown') return '—';
    return trimmed;
};

/**
 * formatRelativeTime — convert an ISO timestamp to a compact relative
 * string suitable for dense tables. The full timestamp is meant to live
 * in the surrounding element's title/hover.
 *
 * Tiers:
 *   - < 60s    →  "just now"
 *   - < 60min  →  "Nm ago"
 *   - < 24h    →  "Nh ago"
 *   - < 7d     →  "Nd ago"
 *   - ≥ 7d     →  ISO date (e.g. "2026-04-15")
 *
 * Future timestamps (clock skew) display as "just now".
 *
 * @example
 * formatRelativeTime(null)                       // '—'
 * formatRelativeTime(new Date().toISOString())   // 'just now'
 */
export const formatRelativeTime = (iso: string | null | undefined): string => {
    if (!iso) return '—';
    let then: number;
    try {
        then = new Date(iso).getTime();
        if (Number.isNaN(then)) return '—';
    } catch {
        return '—';
    }
    const diffSec = Math.max(0, Math.floor((Date.now() - then) / 1000));
    if (diffSec < 60) return 'just now';
    const diffMin = Math.floor(diffSec / 60);
    if (diffMin < 60) return `${diffMin}m ago`;
    const diffHr = Math.floor(diffMin / 60);
    if (diffHr < 24) return `${diffHr}h ago`;
    const diffDay = Math.floor(diffHr / 24);
    if (diffDay < 7) return `${diffDay}d ago`;
    // ≥ 7d: fall back to ISO date (YYYY-MM-DD) for unambiguous reference.
    return iso.slice(0, 10);
};

/**
 * formatAgo — how long ago an ISO time was, in the tiers the backend's `ago()` uses
 * for the texts of System status findings, so the times the panel adds read like the
 * ones in the findings it shows:
 *   - under 120 minutes →  "N min ago"
 *   - under 48 hours    →  "N h ago"
 *   - otherwise         →  "N days ago" (floored)
 *
 * A future time (clock skew) reads "0 min ago". Null for a missing or unparseable time.
 */
export const formatAgo = (iso: string | null | undefined, now: number = Date.now()): string | null => {
    if (!iso) return null;
    const then = Date.parse(iso);
    if (Number.isNaN(then)) return null;
    const minutes = Math.floor(Math.max(0, now - then) / 60000);
    if (minutes < 120) return `${minutes} min ago`;
    const hours = Math.floor(minutes / 60);
    if (hours < 48) return `${hours} h ago`;
    return `${Math.floor(hours / 24)} days ago`;
};

/**
 * formatDecisionDeadline — when an open decision request fails on its own: the task fails
 * at its deadline unless someone decides (ADR #137 §6). The bell gets no deadline while the
 * run is paused, since a pause holds it.
 */
export const formatDecisionDeadline = (deadline: string | null | undefined, now: number = Date.now()): string => {
    if (!deadline) return 'no deadline while paused';
    const at = Date.parse(deadline);
    if (Number.isNaN(at)) return 'no deadline while paused';
    const minutes = Math.ceil((at - now) / 60000);
    if (minutes <= 0) return 'deadline passed';
    if (minutes < 120) return `fails in ${minutes} min`;
    const hours = Math.floor(minutes / 60);
    if (hours < 48) return `fails in ${hours} h`;
    return `fails in ${Math.floor(hours / 24)} days`;
};

const TRIGGER_SOURCE_LABELS: Record<string, string> = {
    console_run: 'Manual',
    schedule: 'Scheduled',
    asset: 'Asset',
    backfill: 'Backfill',
};

/** Map a triggered_by value to a human-readable label. Returns null for 'unknown'/absent. */
export const formatTriggerSource = (value: string | null | undefined): string | null => {
    if (!value || value === 'unknown') return null;
    return TRIGGER_SOURCE_LABELS[value] ?? value;
};

/** A task's status as the console shows it: `waiting` for a row that names none. */
export const shownTaskStatus = (task: { status?: string | null }): string =>
    task.status || 'waiting';

/** A run's status as the run lists show it: a run that is still running says how many of its
 *  tasks failed (`failed_tasks`, ADR #137 §4), since it ends only once every task has. */
export const formatRunStatus = (status: string, failedTasks?: number | null): string =>
    status === 'running' && failedTasks ? `running, ${failedTasks} failed` : status;

// Human-readable schedule label for a pipeline. Single source of truth for
// schedule display — used by the sidebar, command palette, and anywhere else
// a schedule is shown.
//
// assetSchedule (optional): an asset-triggered pipeline has an empty
// `schedule` string (it has no cron/rate — see ADR on asset_subscriptions_table
// registration) but a populated asset_schedule instead. Without checking it,
// such a pipeline is indistinguishable from a genuinely manual one — both
// hit the `!schedule` branch below and show "Manual", which is wrong: an
// asset-triggered pipeline runs automatically, just not on a timer. It reads
// "on <asset>", so an asset's name is not taken for a path.
//
// `full` names every asset of an asset schedule, for a tooltip or an accessible name;
// by default several are counted. Text is never cut here: a narrow column cuts it once,
// with CSS.

const isSchedulePreset = (schedule: string): schedule is SchedulePreset =>
    (SCHEDULE_PRESETS as ReadonlyArray<string>).includes(schedule);

/** The SDK's schedule presets as words; the registry keeps the preset itself. Keyed by the
 *  generated SchedulePreset (sync_enums), so a new preset fails the typecheck until it has a word.
 *  `@once` creates no schedule, so its pipeline is run by hand, as one without a schedule. */
export const SCHEDULE_PRESET_LABELS: Readonly<Record<SchedulePreset, string>> = {
    '@once': 'manual',
    '@hourly': 'hourly',
    '@daily': 'daily',
    '@weekly': 'weekly',
    '@monthly': 'monthly',
    '@yearly': 'yearly',
    '@annually': 'yearly',
};

/** An asset schedule member as a wait_for entry, so one formatter names both: a plain name
 *  becomes an asset entry, a group's members are converted in turn. */
function asWaitForEntry(member: AssetScheduleMember): WaitForEntry {
    if (typeof member === 'string') return { asset_name: member };
    if (isScheduleGroup(member)) return { operator: member.operator, assets: member.assets.map(asWaitForEntry) };
    return member;
}

const isScheduleGroup = (member: Exclude<AssetScheduleMember, string>): member is AssetScheduleInfo =>
    'operator' in member && Array.isArray(member.assets);

/** How many assets an entry names, counting each member of every nested group. */
function countAssets(entry: WaitForEntry): number {
    return isWaitForGroup(entry) ? entry.assets.reduce((n, member) => n + countAssets(member), 0) : 1;
}

export function formatSchedule(
    schedule: string | undefined | null,
    assetSchedule?: AssetScheduleInfo | null,
    { full = false }: { full?: boolean } = {},
): string {
    if (!schedule) {
        if (assetSchedule && assetSchedule.assets.length > 0) {
            const entry = asWaitForEntry(assetSchedule);
            const count = countAssets(entry);
            if (!full && count > 1) return `on ${count} assets`;
            return `on ${formatWaitForEntry(entry)}`;
        }
        return 'manual';
    }

    if (isSchedulePreset(schedule)) return SCHEDULE_PRESET_LABELS[schedule];

    // Rate expressions: rate(1 hour), rate(6 hours)
    const rateMatch = schedule.match(/rate\((\d+)\s*(minute|hour|day)s?\)/i);
    if (rateMatch) {
        const [, val, unit] = rateMatch;
        const abbr: Record<string, string> = { minute: 'min', hour: 'h', day: 'd' };
        return `every ${val}${abbr[unit.toLowerCase()] || unit}`;
    }

    // Cron: cron(min hour dom month dow year). Words only for one time a day, every day or on named
    // weekdays; a schedule limited by a day of the month, a month or a year reads as written.
    const cronMatch = schedule.match(/^cron\((\d+)\s+(\d+)\s+[*?]\s+\*\s+(\S+)\s+\*\)$/);
    if (cronMatch) {
        const [, min, hour, dow] = cronMatch;
        const time = `${hour.padStart(2, '0')}:${min.padStart(2, '0')}`;
        if (dow === '*' || dow === '?') return `daily @ ${time}`;
        if (/^(MON|TUE|WED|THU|FRI|SAT|SUN)([-,](MON|TUE|WED|THU|FRI|SAT|SUN))*$/.test(dow)) {
            return `${dow.replace(/[A-Z]{3}/g, day => day[0] + day.slice(1).toLowerCase())} @ ${time}`;
        }
    }

    // Fallback: the expression as written
    return schedule;
}

export const isWaitForGroup = (entry: WaitForEntry): entry is WaitForGroup =>
    'operator' in entry && Array.isArray(entry.assets);

/** One wait_for entry as text: an asset's name, or a group's members joined by
 *  ` | ` (OR) or ` & ` (AND); a nested group is parenthesised. '' when it has no name. */
export function formatWaitForEntry(entry: WaitForEntry, nested = false): string {
    if (isWaitForGroup(entry)) {
        const label = entry.assets
            .map(member => formatWaitForEntry(member, true))
            .filter(Boolean)
            .join(entry.operator === 'OR' ? ' | ' : ' & ');
        return nested && label ? `(${label})` : label;
    }
    return entry.asset_name || entry.name || '';
}

// Human-readable freshness window for an asset dependency (wait_for's
// freshness_hours). The raw value can be a long repeating decimal —
// Asset.within(minutes=2) produces 0.0333333333333333 — so this picks
// whichever unit (days/hours/minutes) renders cleanly, rounding to at most
// one decimal place rather than showing the raw float.
export function formatFreshnessWindow(hours: number): string {
    if (hours >= 24 && hours % 24 === 0) return `${hours / 24}d`;
    if (hours >= 1) {
        const rounded = Math.round(hours * 10) / 10;
        return `${rounded}h`;
    }
    return `${Math.round(hours * 60)}m`;
}

// Same conversion, as a full sentence fragment for tooltips
// ("Must be fresh within {formatFreshnessWindowLong(hours)}").
export function formatFreshnessWindowLong(hours: number): string {
    if (hours >= 24 && hours % 24 === 0) {
        const days = hours / 24;
        return `${days} day${days !== 1 ? 's' : ''}`;
    }
    if (hours >= 1) {
        const rounded = Math.round(hours * 10) / 10;
        return `${rounded} hour${rounded !== 1 ? 's' : ''}`;
    }
    const minutes = Math.round(hours * 60);
    return `${minutes} minute${minutes !== 1 ? 's' : ''}`;
}
