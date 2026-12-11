/**
 * TelemetrySection — Settings → Telemetry (ADR #143 §5).
 *
 * Shows what the platform sends once a day and turns it off in one click: the
 * setting with its switch, the installation id, the next ping as the sweeper
 * would build it now (shown while telemetry is off too), and the last ping as
 * sent with its time and the receiver's answer. Free in every build; saving
 * needs the `write` scope, and a refused save says "Could not save".
 */

import React from 'react';
import { useSetTelemetryMutation, useTelemetryQuery } from '@/hooks/queries/useTelemetry';
import type { TelemetryLastPing, TelemetryState } from '@/hooks/queries/useTelemetry';
import type { TelemetryOutcome, TelemetrySetting } from '@/generated/enums';
import { CollapsibleJsonBlock } from '@/components/TaskDetailModal/CollapsibleJsonBlock';
import { BarChart3, ExternalLink, Loader2 } from '@/utils/icons';

/** `2026-12-10 00:00 UTC`; a value that is not a time is shown as it came. */
function formatUtc(iso: string): string {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return `${d.toISOString().slice(0, 16).replace('T', ' ')} UTC`;
}

/** When the next ping goes. On, with no time and an error, the row could not be read: the error shows below. */
function nextPingLabel(data: Pick<TelemetryState, 'setting' | 'next_ping_at' | 'next_ping_error'>): string {
    if (data.next_ping_at !== null) return `Not before ${formatUtc(data.next_ping_at)}`;
    return data.setting === 'enable' && data.next_ping_error
        ? 'Unknown: the time of the next ping could not be worked out.'
        : 'None: telemetry is off.';
}

function outcomeLabel(outcome: TelemetryOutcome): string {
    if (outcome === 'delivered') return 'Delivered';
    if (outcome === 'refused') return 'Refused by the receiver (a fault of the sender)';
    if (outcome === 'failed') return 'Not delivered; tried again the next UTC day';
    return String(outcome);
}

/** The body as sent: pretty-printed when it is JSON, else as it is. */
function SentBody({ body }: { body: string }) {
    if (body === '') return <p>Nothing was sent.</p>;
    let parsed: unknown;
    try {
        parsed = JSON.parse(body);
    } catch {
        // Not JSON: the raw text below is what was sent.
        return <pre className="td-output-json" aria-label="Last ping as sent">{body}</pre>;
    }
    return <CollapsibleJsonBlock value={parsed} ariaLabel="Last ping as sent" />;
}

function LastPing({ ping }: { ping: TelemetryLastPing | null }) {
    if (ping === null) return <p>No ping sent yet.</p>;
    return (
        <>
            <dl className="settings-kv">
                <dt>Sent</dt>
                <dd>{formatUtc(ping.sent_at)}</dd>
                <dt>Outcome</dt>
                <dd>{outcomeLabel(ping.outcome)}</dd>
                <dt>Status</dt>
                <dd>{ping.status === null ? 'No answer' : `HTTP ${ping.status}`}</dd>
                <dt>Answer</dt>
                <dd>{ping.answer || '—'}</dd>
            </dl>
            <SentBody body={ping.body} />
        </>
    );
}

export function TelemetrySection() {
    const { data, isLoading, isError, refetch } = useTelemetryQuery();
    const setTelemetry = useSetTelemetryMutation();
    const saving = setTelemetry.isPending;

    const onToggle = (e: React.ChangeEvent<HTMLInputElement>) => {
        const next: TelemetrySetting = e.target.checked ? 'enable' : 'disable';
        setTelemetry.mutate(next);
    };

    return (
        <div className="settings-section">
            <div className="settings-section-header">
                <BarChart3 size={18} />
                <h3>Telemetry</h3>
            </div>

            <p className="settings-section-desc">
                Once a day this platform sends one anonymous ping to the Polyris maintainers: the
                version, the AWS region, counts of pipelines, tasks and runs, and which features are
                used, under a random installation id. Never a name, an ARN, an account id or any data
                of your pipelines.
                {data && (
                    <>
                        {' '}
                        <a href={data.link} target="_blank" rel="noopener noreferrer" className="settings-link">
                            What we collect <ExternalLink size={12} />
                        </a>
                    </>
                )}
            </p>

            {isLoading ? (
                <div className="settings-loading"><Loader2 size={16} className="spin" /> Loading…</div>
            ) : !data ? (
                <div className="settings-error">
                    <span>Could not load the telemetry settings.</span>{' '}
                    <button type="button" className="btn-link" onClick={() => refetch()}>Try again</button>
                </div>
            ) : (
                <>
                    <div className="settings-field-row">
                        <input
                            id="telemetry-enabled"
                            type="checkbox"
                            checked={data.setting === 'enable'}
                            disabled={saving}
                            onChange={onToggle}
                        />
                        <label htmlFor="telemetry-enabled">Send the daily ping</label>
                        {saving && <Loader2 size={14} className="spin" />}
                    </div>
                    {data.setting === null && (
                        <p className="settings-current-hint">Not set: nothing is sent until you turn it on.</p>
                    )}
                    {setTelemetry.isError && <div className="settings-error">Could not save. Please try again.</div>}

                    <div className="settings-subsection">
                        <h4>Installation id</h4>
                        {data.installation_id === null
                            ? <p>Assigned when telemetry is first turned on.</p>
                            : <p><code className="text-mono">{data.installation_id}</code></p>}
                    </div>

                    <div className="settings-subsection">
                        <h4>Next ping</h4>
                        <p>{nextPingLabel(data)}</p>
                        {data.next_ping !== null ? (
                            <CollapsibleJsonBlock value={data.next_ping} ariaLabel="Next ping" />
                        ) : (
                            <div className="settings-error">
                                Could not build the next ping{data.next_ping_error ? `: ${data.next_ping_error}` : '.'}
                            </div>
                        )}
                    </div>

                    <div className="settings-subsection">
                        <h4>Last ping</h4>
                        <LastPing ping={data.last_ping} />
                    </div>
                </>
            )}
            {isError && data && (
                <div className="settings-error">Could not refresh the telemetry settings.</div>
            )}
        </div>
    );
}
