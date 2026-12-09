/**
 * Telemetry setting hooks (ADR #143 §5).
 *
 * Reads what Settings → Telemetry shows (the setting, the installation id, the
 * last ping as sent and the next one) and writes the setting. Free in every
 * build; PUT needs the `write` scope, so a read-only token gets 403, which the
 * caller surfaces as "Could not save".
 *
 * A failed read throws: the section shows an error, never a made-up "off".
 */
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { api, isOk, ApiError } from '../../utils';
import { queryKeys } from '../../lib/queryClient';
import type { TelemetryOutcome, TelemetrySetting } from '@/generated/enums';

/** The last ping the sweeper sent, as the row `_telemetry` keeps it. */
export interface TelemetryLastPing {
    sent_at: string;
    /** The HTTP status; null when no answer came (a timeout). */
    status: number | null;
    answer: string;
    outcome: TelemetryOutcome;
    /** The JSON exactly as sent; empty when nothing could be built. */
    body: string;
}

/** The answer of `GET /api/telemetry` and `PUT /api/telemetry`. */
export interface TelemetryState {
    /** null: never set, and nothing is sent. */
    setting: TelemetrySetting | null;
    /** null until telemetry is first turned on. */
    installation_id: string | null;
    last_ping: TelemetryLastPing | null;
    /** null: no ping will go (telemetry is off). */
    next_ping_at: string | null;
    /** The JSON the sweeper would send now; shown while telemetry is off too. */
    next_ping: Record<string, unknown> | null;
    /** Why `next_ping` could not be built. */
    next_ping_error: string | null;
    /** The "What we collect" page. */
    link: string;
}

function asTelemetryState(data: unknown): TelemetryState {
    if (typeof data !== 'object' || data === null || !('setting' in data) || !('link' in data)) {
        throw new ApiError('Unexpected answer from /api/telemetry');
    }
    return data as TelemetryState;
}

/** Read the telemetry setting, the last ping and the next one. */
export function useTelemetryQuery() {
    return useQuery<TelemetryState>({
        queryKey: queryKeys.telemetry,
        queryFn: async () => {
            const result = await api.get('/telemetry');
            if (!isOk(result)) {
                throw new ApiError(result.error, result.status);
            }
            return asTelemetryState(result.data);
        },
        staleTime: 30 * 1000,
    });
}

/** Write the setting; the query refetches before the mutation settles, so the switch never flips back. */
export function useSetTelemetryMutation() {
    const qc = useQueryClient();
    return useMutation({
        mutationFn: async (setting: TelemetrySetting) => {
            const result = await api.put('/telemetry', { setting });
            if (!isOk(result)) {
                throw new ApiError(result.error, result.status);
            }
            return result;
        },
        onSuccess: () => qc.invalidateQueries({ queryKey: queryKeys.telemetry }),
    });
}
