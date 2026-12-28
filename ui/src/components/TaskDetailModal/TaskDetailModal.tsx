import React, { useState, useMemo } from 'react';

import { Button } from '@/components/ui/button';
import { TASK_SETTLED_STATUSES } from '@/generated/enums';
import { formatDate, formatEventTime, buildAwsConsoleUrl, getUpstreamCount, getDownstreamCount, waitUntilMs, shownTaskStatus } from '../../utils';
import { formatDateTime, formatFreshnessWindow, formatFreshnessWindowLong, formatWaitForEntry, isWaitForGroup } from '../../utils/formatters';
import { logger } from '../../utils/logger';
import { useKeyboardShortcuts } from '../../hooks';
import { useTaskOutput } from '../../hooks/useTaskOutput';
import { 
    StatusIcon, 
    CheckCircle2, 
    XCircle, 
    Clock, 
    Pause,
    StopCircle,
    Play,
    SkipForward,
    RotateCcw,
    Repeat2,
    RefreshCw,
    Target,
    CircleDot,
    Copy,
    ExternalLink,
    FileText,
    Zap,
    X,
    Info,
    Check,
    User,
    Database,
    Hourglass,
    AlertTriangle,
    Calendar,
    Rocket,
    Wrench,
} from '../../utils/icons';
import { CountdownTimer } from '../CountdownTimer';
import { BaseModal } from '../BaseModal';
import { LiveDuration } from './LiveDuration';
import { ErrorDisplay, serializeErrorForDisplay } from './ErrorDisplay';
import { CollapsibleJsonBlock } from './CollapsibleJsonBlock';
import { CollapsibleSection } from './CollapsibleSection';
import { OutputCard } from './OutputCard';
import {
    detectManualResolution,
    formatManualResolution,
    statusForResolution,
    variantForResolution,
} from './manualResolution';
import { useAppStore } from '../../stores/useAppStore';
import type { FailedProducer, Task, TaskDetailModalProps } from '@/types';
import { paidSurface } from '@/ee-active.generated';

/**
 * TaskDetailModal - Modal window for viewing task details
 * Split into sub-components: ConsecutiveProgress, LiveDuration, DependencyStatusList, ErrorDisplay
 */

export function TaskDetailModal({ 
    task,
    tasks,
    dag,
    pipelines,
    taskEvents,
    taskEventsLoading,
    onClose,
    onAction,
    onRunAction,
    onTaskSelect,
    onOpenPipeline,
    onPauseResume,
    serverOffsetMs = 0,
 }: TaskDetailModalProps) {
    const [activeTab, setActiveTab] = useState('details');

    // Tab switching per ADR #64 (revised v0.78.5). Numeric keys are
    // reserved for global nav (App.tsx); modals use letters matching
    // first letter of tab content. Enabled only when modal is open.
    useKeyboardShortcuts({
        'd': () => setActiveTab('details'),
        'h': () => setActiveTab('timeline'),  // the History tab
        'a': () => setActiveTab('actions'),
        'o': () => setActiveTab('output'),
    }, { enabled: !!task });

    // Fetch the task's stored output only while the Output tab is open (lazy).
    const taskOutput = useTaskOutput(task, activeTab === 'output');
    
    // Calculate upstream/downstream counts using shared utilities
    // NOTE: Must be called before early return to satisfy Rules of Hooks
    const upstreamCount = useMemo(() => task ? getUpstreamCount(task.task_name, dag) : 0, [task, dag]);
    const downstreamCount = useMemo(() => task ? getDownstreamCount(task.task_name, dag) : 0, [task, dag]);
    
    // Detect if this task runs a child pipeline (sfn task whose ARN matches a registered pipeline)
    const childPipeline = useMemo(() => {
        if (!task?.task_arn || !pipelines?.length) return null;
        return pipelines.find(p => p.arn === task.task_arn);
    }, [task, pipelines]);
    
    if (!task) return null;
    
    return (
        <BaseModal isOpen={true} onClose={onClose} className="td-task-modal">
            {/* Header */}
            <div className="td-task-modal-header">
                <div className="td-task-modal-title">
                    <div className={`td-task-icon task-icon-${task.status || 'waiting'}`}>
                        <StatusIcon status={task.status} size={20} />
                    </div>
                    <div>
                        <div className="td-task-title">{task.task_name}</div>
                        <span className={`task-status-badge ${shownTaskStatus(task)}`} aria-label={`Task status: ${shownTaskStatus(task)}`}>
                            {shownTaskStatus(task)}
                        </span>
                    </div>
                </div>
                <button className="modal-close" onClick={onClose} aria-label="Close task details"><X size={18} /></button>
            </div>
            
            {/* Notification failure warning */}
            {task.notification_failed && (
                <div className="td-notification-warning" role="alert">
                    <AlertTriangle size={14} />
                    <span>Notification delivery failed — use the buttons below or the console API to skip, fail, or restart this task</span>
                </div>
            )}
            
            {/* Tabs */}
            <div className="nav-tabs" role="tablist" aria-label="Task detail sections">
                <div 
                    className={`nav-tab nav-tab--lg ${activeTab === 'details' ? 'active' : ''}`} 
                    onClick={() => setActiveTab('details')}
                    role="tab"
                    aria-selected={activeTab === 'details'}
                    tabIndex={activeTab === 'details' ? 0 : -1}
                    onKeyDown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); setActiveTab('details'); } }}
                >
                    <FileText size={14} /> Details
                </div>
                <div 
                    className={`nav-tab nav-tab--lg ${activeTab === 'timeline' ? 'active' : ''}`} 
                    onClick={() => setActiveTab('timeline')}
                    role="tab"
                    aria-selected={activeTab === 'timeline'}
                    tabIndex={activeTab === 'timeline' ? 0 : -1}
                    onKeyDown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); setActiveTab('timeline'); } }}
                >
                    <Clock size={14} /> History
                </div>
                <div 
                    className={`nav-tab nav-tab--lg ${activeTab === 'output' ? 'active' : ''}`} 
                    onClick={() => setActiveTab('output')}
                    role="tab"
                    aria-selected={activeTab === 'output'}
                    tabIndex={activeTab === 'output' ? 0 : -1}
                    onKeyDown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); setActiveTab('output'); } }}
                >
                    <Database size={14} /> Input / Output
                </div>
                {onAction && (
                <div 
                    className={`nav-tab nav-tab--lg ${activeTab === 'actions' ? 'active' : ''}`} 
                    onClick={() => setActiveTab('actions')}
                    role="tab"
                    aria-selected={activeTab === 'actions'}
                    tabIndex={activeTab === 'actions' ? 0 : -1}
                    onKeyDown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); setActiveTab('actions'); } }}
                >
                    <Zap size={14} /> Actions
                </div>
                )}
            </div>
            
            {/* Content */}
            <div className="td-task-modal-content">
                {activeTab === 'details' ? (
                    <DetailsTab
                        task={task}
                        tasks={tasks}
                        dag={dag}
                        childPipeline={childPipeline}
                        serverOffsetMs={serverOffsetMs}
                        onTaskSelect={onTaskSelect}
                        onOpenPipeline={onOpenPipeline}
                        onPauseResume={onPauseResume}
                    />
                ) : activeTab === 'timeline' ? (
                    <TimelineTab
                        task={task}
                        taskEvents={taskEvents}
                        taskEventsLoading={taskEventsLoading}
                    />
                ) : activeTab === 'output' ? (
                    <OutputTab
                        input={taskOutput.input}
                        output={taskOutput.output}
                        truncated={taskOutput.truncated}
                        loading={taskOutput.loading}
                        loaded={taskOutput.loaded}
                        taskStatus={task.status}
                        outputRowRunId={taskOutput.outputRowRunId}
                        inputRowRunId={taskOutput.inputRowRunId}
                        expectedRunId={taskOutput.expectedRunId}
                    />
                ) : onAction ? (
                    <ActionsTab
                        task={task}
                        upstreamCount={upstreamCount}
                        downstreamCount={downstreamCount}
                        onAction={onAction}
                        onRunAction={onRunAction}
                        onClose={onClose}
                    />
                ) : null}
            </div>
                
                {/* Footer */}
                <div className="td-task-modal-footer">
                    <div className="td-task-modal-hint">
                        <Info size={14} /> Click a task in DAG to open details
                    </div>
                    <Button variant="secondary" onClick={onClose}>Close</Button>
                </div>
        </BaseModal>
    );
}

// =============================================================================
// Tab Components
// =============================================================================

/** How the task that keeps an asset from being written failed (`FailedProducer.status`). */
const PRODUCER_FAILURE: Record<string, string> = {
    waiting_decision: 'failed and waits for a decision',
    failed: 'failed',
    upstream_failed: 'did not run: a task before it failed',
    stopped: 'was stopped',
    aborted: 'was aborted',
};

/** The failure that keeps an asset from being written, under the reason that names the asset. */
function FailedProducerLine({ producer: p, onOpen }: { producer: FailedProducer; onOpen: () => void }) {
    return (
        <div className="td-failed-producer">
            <code>{p.failed_task}</code> of{' '}
            <button onClick={onOpen} className="td-inline-link" title={`Open ${p.pipeline_name} pipeline`}>
                {p.pipeline_name}
            </button>
            {` ${PRODUCER_FAILURE[p.status] ?? p.status}. `}
            {p.failed_task === p.task_name
                ? 'It writes this data.'
                : <><code>{p.task_name}</code>, which writes this data, needs it.</>}
        </div>
    );
}

interface DetailsTabProps {
    task: Task;
    tasks: Task[];
    dag: TaskDetailModalProps['dag'];
    childPipeline: { name: string } | null | undefined;
    serverOffsetMs: number;
    onTaskSelect: TaskDetailModalProps['onTaskSelect'];
    onOpenPipeline: TaskDetailModalProps['onOpenPipeline'];
    onPauseResume: TaskDetailModalProps['onPauseResume'];
}

function DetailsTab({ task, tasks, dag, childPipeline, serverOffsetMs, onTaskSelect, onOpenPipeline, onPauseResume }: DetailsTabProps) {
    // Team-tier task-modal sub-components (absent in the OSS build) — ADR #99.
    const ConsecutiveProgress = paidSurface.ConsecutiveProgress;
    const DependencyStatusList = paidSurface.DependencyStatusList;

    const [copiedKey, setCopiedKey] = useState<string | null>(null);
    const handleCopy = (key: string, text: string) => {
        navigator.clipboard.writeText(text);
        setCopiedKey(key);
        setTimeout(() => setCopiedKey(null), 1500);
    };

    return (
        <div className="td-task-details-grid">
            {/* Paused task message */}
            {task.status === 'waiting_paused' && (
                    <div className="td-paused-task-message">
                        <div className="td-paused-task-icon"><Pause size={24} className="text-amber-500" /></div>
                        <div className="td-paused-task-text">
                            <strong>Pipeline paused</strong>
                            <p>This task is ready to run but waiting for the pipeline to resume.</p>
                        </div>
                        <Button size="sm" className="bg-green-600 hover:bg-green-700" onClick={onPauseResume}>
                            <Play size={14} /> Resume
                        </Button>
                    </div>
                )}

            {/* Decision required message */}
            {task.status === 'waiting_decision' && (
                <div className="td-paused-task-message">
                    <div className="td-paused-task-icon"><CircleDot size={24} className="text-orange-500" /></div>
                    <div className="td-paused-task-text">
                        <strong>Decision required</strong>
                        <p>This task is waiting for a manual decision. Go to the Actions tab to proceed.</p>
                    </div>
                </div>
            )}

            {/* Why it waits (ADR #137 §1): the dispatcher's reasons, since when, its deadline and the rule's verdict */}
            {(task.reasons?.length || task.deadline || task.dependency_verdict) ? (
                <div className="detail-section td-why-waits">
                    <div className="detail-label">Why it waits</div>
                    {task.reasons && task.reasons.length > 0 && (
                        <ul className="td-why-waits-reasons">
                            {task.reasons.map(reason => {
                                const producers = task.failed_producers?.filter(p => reason.startsWith(`${p.asset}: `));
                                return (
                                    <li key={reason}>
                                        {reason}
                                        {producers?.map(p => (
                                            <FailedProducerLine
                                                key={`${p.pipeline_name} ${p.task_name}`}
                                                producer={p}
                                                onOpen={() => onOpenPipeline(p.pipeline_name, task.date || null)}
                                            />
                                        ))}
                                    </li>
                                );
                            })}
                        </ul>
                    )}
                    {task.failed_producers === null && (
                        <p className="text-sm text-secondary">
                            <span>Could not check whether a task that writes this data failed.</span>
                        </p>
                    )}
                    {task.dependency_verdict && (
                        <p className="text-sm text-secondary"><span>Upstreams: {task.dependency_verdict.reason}</span></p>
                    )}
                    <p className="text-sm text-secondary">
                        <span>
                            {task.reasons_at ? `Since ${formatDateTime(task.reasons_at)}` : ''}
                            {task.reasons_at && (task.deadline || task.countdown_end) ? ' · ' : ''}
                            {task.countdown_end ? `starts ${formatDateTime(task.countdown_end)}` : ''}
                            {task.deadline ? `deadline ${formatDateTime(task.deadline)}` : ''}
                        </span>
                    </p>
                </div>
            ) : null}

            {/* Failure — shown at top so it is visible without scrolling */}
            {task.error && (
                <div className="detail-section td-error-section">
                    <div className="detail-label td-flex-between">
                        <span>Error</span>
                        <div className="td-flex-row">
                            {copiedKey === 'error' && <span className="td-copy-feedback">Copied!</span>}
                            <Button
                                variant="ghost"
                                size="icon"
                                className="h-6 w-6 opacity-60 hover:opacity-100"
                                onClick={() => handleCopy('error', serializeErrorForDisplay(task.error ?? null))}
                                title="Copy error"
                                aria-label={copiedKey === 'error' ? 'Copied' : 'Copy error'}
                            >{copiedKey === 'error' ? <CheckCircle2 size={14} /> : <Copy size={14} />}</Button>
                        </div>
                    </div>
                    <ErrorDisplay error={task.error} />
                </div>
            )}

                {/* Duration Stats */}
                <div className="td-duration-stats">
                    <div className="td-duration-stat">
                        <div className="td-duration-value text-accent">
                            <LiveDuration task={task} />
                        </div>
                        <div className="td-duration-label">Duration</div>
                    </div>
                    <div className="td-duration-stat">
                        <div className="td-duration-value">
                            <StatusIcon status={task.status} size={22} />
                        </div>
                        <div className="td-duration-label">Status</div>
                    </div>
                    <div className="td-duration-stat">
                        <div className="td-duration-value text-secondary">
                            {task.dependencies?.length || 0}
                        </div>
                        <div className="td-duration-label">Dependencies</div>
                    </div>
                    {/* ADR #125 — two distinct chips so the operator can tell a human
                        Restart (↻) apart from an automatic in-SFN retry (⭮). Each
                        appears only when its counter is > 0; aria-label spells both out
                        for screen readers. */}
                    {((task.restarts != null && task.restarts > 0) ||
                      (task.retry_attempt != null && task.retry_attempt > 0)) && (
                        <div className="td-duration-stat">
                            <div
                                className="td-duration-value text-secondary td-attempt-chips"
                                aria-label={[
                                    task.restarts != null && task.restarts > 0
                                        ? `Manual restart ${task.restarts}`
                                        : null,
                                    task.retry_attempt != null && task.retry_attempt > 0
                                        ? `Auto-retry ${task.retry_attempt}` +
                                          (task.max_retries ? ` of ${task.max_retries}` : '')
                                        : null,
                                ].filter(Boolean).join(', ')}
                            >
                                {task.restarts != null && task.restarts > 0 && (
                                    <span
                                        className="td-attempt-chip"
                                        title="Manual restarts"
                                        aria-label={`Manual restart ${task.restarts}`}
                                    >
                                        <Repeat2 size={12} aria-hidden={true} /> {task.restarts}
                                    </span>
                                )}
                                {task.retry_attempt != null && task.retry_attempt > 0 && (
                                    <span
                                        className="td-attempt-chip"
                                        title={`Auto-retries: ${task.retry_attempt}${task.max_retries != null && task.max_retries > 0 ? ` of ${task.max_retries}` : ''}`}
                                        aria-label={`Auto-retry ${task.retry_attempt}${task.max_retries != null && task.max_retries > 0 ? ` of ${task.max_retries}` : ''}`}
                                    >
                                        <RefreshCw size={12} aria-hidden={true} /> {task.retry_attempt}
                                        {task.max_retries != null && task.max_retries > 0 && (
                                            <span className="td-attempt-max">/{task.max_retries}</span>
                                        )}
                                    </span>
                                )}
                            </div>
                            <div className="td-duration-label">Attempt</div>
                        </div>
                    )}
                </div>
                
                {/* Main details */}
                <div className="detail-columns">
                    <div className="detail-column">
                        <div className="detail-section">
                            <div className="detail-label">Execution Name</div>
                            <div className="detail-value td-mono td-flex-row">
                                <span className="td-ellipsis">{task.execution_name || '-'}</span>
                                {task.execution_name && (
                                    <>
                                        {copiedKey === 'execution_name' && <span className="td-copy-feedback">Copied!</span>}
                                        <Button
                                            variant="ghost"
                                            size="icon"
                                            className="h-6 w-6 opacity-60 hover:opacity-100"
                                            onClick={() => handleCopy('execution_name', task.execution_name)}
                                            title="Copy to clipboard"
                                            aria-label={copiedKey === 'execution_name' ? 'Copied' : 'Copy to clipboard'}
                                        >{copiedKey === 'execution_name' ? <CheckCircle2 size={14} /> : <Copy size={14} />}</Button>
                                    </>
                                )}
                            </div>
                        </div>

                        {childPipeline && onOpenPipeline && (
                            <div className="detail-section">
                                <div className="detail-label">Child Pipeline</div>
                                <div className="detail-value">
                                    <button
                                        onClick={() => onOpenPipeline(childPipeline.name, task.date || null)}
                                        className="td-link-primary td-child-pipeline-btn"
                                        title={`Open ${childPipeline.name} pipeline`}
                                    >
                                        <ExternalLink size={12} /> {childPipeline.name} →
                                    </button>
                                </div>
                            </div>
                        )}

                        {task.pipeline_execution && (
                            <div className="detail-section">
                                <div className="detail-label">Pipeline Execution</div>
                                <div className="detail-value td-mono text-xs td-flex-row">
                                    <span className="td-ellipsis" title={task.pipeline_execution}>
                                        {task.pipeline_execution}
                                    </span>
                                    {copiedKey === 'pipeline_execution' && <span className="td-copy-feedback">Copied!</span>}
                                    <Button
                                        variant="ghost"
                                        size="icon"
                                        className="h-6 w-6 opacity-60 hover:opacity-100"
                                        onClick={() => handleCopy('pipeline_execution', task.pipeline_execution ?? '')}
                                        title="Copy full execution ID"
                                        aria-label={copiedKey === 'pipeline_execution' ? 'Copied' : 'Copy full execution ID'}
                                    >{copiedKey === 'pipeline_execution' ? <CheckCircle2 size={14} /> : <Copy size={14} />}</Button>
                                </div>
                            </div>
                        )}

                        {/* Timeline: Started | Queued | Finished — one line */}
                        <div className="td-compact-meta">
                            <div className="td-compact-meta-item">
                                <div className="detail-label">Started</div>
                                <div className="detail-value">{formatDate(task.running_at || task.started_at)}</div>
                            </div>
                            {task.running_at && task.started_at && task.running_at !== task.started_at && (
                                <div className="td-compact-meta-item">
                                    <div className="detail-label">Queued</div>
                                    <div className="detail-value">{formatDate(task.started_at)}</div>
                                </div>
                            )}
                            <div className="td-compact-meta-item">
                                <div className="detail-label">Finished</div>
                                <div className="detail-value">{formatDate(task.finished_at)}</div>
                            </div>
                        </div>
                    </div>
                    
                    <div className="detail-column">
                        {/* Wait Before - with live countdown */}
                        <CountdownTimer 
                            waitBefore={Number(task.wait_before || dag?.nodes?.find(n => n.id === task.task_name)?.wait_before || 0)}
                            waitDelayUntilMs={waitUntilMs(task) ?? null}
                            waitDelayStartedMs={task.wait_delay_started_ms ?? null}
                            status={task.status}
                            serverOffsetMs={serverOffsetMs}
                        />
                        
                        {DependencyStatusList && (
                        <div className="detail-section">
                            <div className="detail-label">Dependencies</div>
                            <DependencyStatusList task={task} tasks={tasks} onTaskSelect={onTaskSelect} />
                        </div>
                        )}
                        
                        {/* Asset Dependencies (wait_for) */}
                        {task.wait_for && (() => {
                            try {
                                const waitFor = typeof task.wait_for === 'string' 
                                    ? JSON.parse(task.wait_for) 
                                    : task.wait_for;
                                if (Array.isArray(waitFor) && waitFor.length > 0) {
                                    return (
                                        <div className="detail-section">
                                            <div className="detail-label"><Database size={12} /> Asset Dependencies</div>
                                            <div className="td-deps-list">
                                                {waitFor.map((asset, idx) => {
                                                    const name = formatWaitForEntry(asset) || 'unknown';
                                                    const freshness = asset.freshness_hours;
                                                    const consecutive = asset.consecutive_days;
                                                    const title = isWaitForGroup(asset)
                                                        ? (asset.operator === 'OR' ? 'Any one of these assets' : 'All of these assets')
                                                        : consecutive
                                                            ? `Requires ${consecutive} consecutive days of data`
                                                            : freshness
                                                                ? `Must be fresh within ${formatFreshnessWindowLong(freshness)}`
                                                                : 'Latest available';
                                                    return (
                                                        <span 
                                                            key={idx} 
                                                            className="td-dep-tag td-asset-dep" 
                                                            title={title}
                                                        >
                                                            <Database size={12} /> 
                                                            {name}
                                                            {freshness && <span className="td-freshness-badge"><Hourglass size={10} /> {formatFreshnessWindow(freshness)}</span>}
                                                            {consecutive && <span className="td-freshness-badge"><Calendar size={10} /> {consecutive}d</span>}
                                                        </span>
                                                    );
                                                })}
                                            </div>
                                            {waitFor.some(a => a.consecutive_days) && ConsecutiveProgress && (
                                                <ConsecutiveProgress 
                                                    waitFor={waitFor} 
                                                    referenceDate={task.date ?? ''} 
                                                />
                                            )}
                                        </div>
                                    );
                                }
                            } catch (e: unknown) {
                                logger.warn('TaskDetail', 'Failed to parse wait_for', e);
                            }
                            return null;
                        })()}
                        
                        {(task.trigger_rule && task.trigger_rule !== 'all_success') && (
                            <div className="detail-section">
                                <div className="detail-label"><Target size={12} /> Trigger Rule</div>
                                <div className="detail-value text-mono">{task.trigger_rule}</div>
                            </div>
                        )}
                        
                        {/* AWS Console Links — shown when ARNs are present, or while
                            running so the user knows where to look once the ARN lands. */}
                        {(task.task_execution_arn || task.run_task_arn || task.status === 'running') && (
                            <div className="detail-section">
                                <div className="detail-label">AWS Console</div>
                                <div className="flex flex-col gap-xs mt-sm">
                                    {/* buildAwsConsoleUrl only builds a Step Functions console
                                        URL, so the direct "Task" link is correct only when the
                                        task's execution ARN is itself a Step Functions execution
                                        (SFN tasks). Other task types (ECS / Glue / Athena / …)
                                        have no states ARN, so they get only the run_task link —
                                        AWS's own console surfaces the real resource link on the
                                        run_task execution page (ADR #137 §1). */}
                                    {task.task_execution_arn?.includes(':states:') && (
                                        <a
                                            href={buildAwsConsoleUrl(task.task_execution_arn)}
                                            target="_blank"
                                            rel="noopener noreferrer"
                                            className="td-link-primary"
                                        >
                                            <FileText size={12} /> Task
                                            <ExternalLink size={10} className="opacity-50" />
                                        </a>
                                    )}
                                    {task.run_task_arn ? (
                                        <a
                                            href={buildAwsConsoleUrl(task.run_task_arn)}
                                            target="_blank"
                                            rel="noopener noreferrer"
                                            className="td-link-primary"
                                        >
                                            <RotateCcw size={12} /> run_task
                                            <ExternalLink size={10} className="opacity-50" />
                                        </a>
                                    ) : task.status === 'running' && (
                                        <span className="td-link-muted td-link-pending" title="The execution's ARN appears once its run_task starts">
                                            <RotateCcw size={12} /> run_task — awaiting start
                                        </span>
                                    )}
                                </div>
                            </div>
                        )}

                        {task.task_type && (
                            <div className="detail-section">
                                <div className="detail-label">Task Type</div>
                                <div className="detail-value">
                                    <span className="td-task-type-badge">{task.task_type}</span>
                                </div>
                            </div>
                        )}
                    </div>
                </div>

            </div>
    );
}

// =============================================================================
// Timeline Tab
// =============================================================================

interface TimelineTabProps {
    task: Task;
    taskEvents: TaskDetailModalProps['taskEvents'];
    taskEventsLoading: boolean;
}

const EVENT_LABELS: Record<string, string> = {
    DEPS_READY: 'Deps ready',
    DEPS_SKIPPED: 'Deps skipped',
    DEPS_BLOCKED: 'Deps blocked',
    TASK_STARTED: 'Started',
    TASK_RETRY_STARTED: 'Auto-retry',
    TASK_FINISHED: 'Finished',
    MANUAL_DECISION: 'Decision',
};

function TimelineTab({ task, taskEvents, taskEventsLoading }: TimelineTabProps) {
    return (
        <div className="td-status-history-container">
            {taskEventsLoading ? (
                <div className="td-status-history-loading">Loading events...</div>
            ) : taskEvents.length > 0 ? (
                <>
                    <div className="td-status-history-disclaimer success">
                        <Check size={14} className="inline mr-1" /> Real events from task execution ({taskEvents.length} events)
                    </div>
                    <div className="td-status-history-events">
                        {taskEvents.map((evt, idx) => (
                            <div key={idx} className="td-status-event">
                                <span className="td-event-time">{formatEventTime(evt.event_time)}</span>
                                <span className={`td-event-badge td-event-${evt.event_type.toLowerCase().replaceAll('_', '-')}`}>
                                    {EVENT_LABELS[evt.event_type] ?? evt.event_type.replaceAll('_', ' ')}
                                </span>
                                <span className="td-event-text">
                                    {evt.event_type === 'DEPS_READY' && `Dependencies satisfied${evt.dependencies ? `: ${evt.dependencies}` : ''}`}
                                    {evt.event_type === 'DEPS_SKIPPED' && `Trigger condition not met: ${evt.reason || 'task skipped'}`}
                                    {evt.event_type === 'DEPS_BLOCKED' && `Blocked: ${evt.reason || 'upstream failed'}`}
                                    {evt.event_type === 'TASK_STARTED' && `${evt.task_type || 'Task'} execution started${evt.task_arn ? ` (${evt.task_arn.split(':').pop()})` : ''}`}
                                    {/* ADR #125 — automatic retry re-dispatch */}
                                    {evt.event_type === 'TASK_RETRY_STARTED' && (
                                        <>Auto-retry {evt.retry_attempt || 1}{task.max_retries ? ` of ${task.max_retries}` : ''}: {evt.task_type || 'task'} re-dispatched</>
                                    )}
                                    {evt.event_type === 'TASK_FINISHED' && evt.status === 'success' && (
                                        <>Task completed successfully{evt.retry_attempt && evt.retry_attempt > 0 ? ` on retry ${evt.retry_attempt}` : ''}</>
                                    )}
                                    {evt.event_type === 'TASK_FINISHED' && evt.status === 'failed' && (
                                        <>Task failed{evt.retry_attempt && evt.retry_attempt > 0 ? ` after retry ${evt.retry_attempt}` : ''}{evt.error_summary ? `: ${evt.error_summary}` : ''}</>
                                    )}
                                    {evt.event_type === 'MANUAL_DECISION' && <><User size={12} className="inline mr-1" />{evt.decision?.toUpperCase() || 'Action'}: {evt.reason || 'via UI'}</>}
                                    {!['DEPS_READY', 'DEPS_SKIPPED', 'DEPS_BLOCKED', 'TASK_STARTED', 'TASK_RETRY_STARTED', 'TASK_FINISHED', 'MANUAL_DECISION'].includes(evt.event_type) && evt.event_type}
                                </span>
                            </div>
                        ))}
                    </div>
                </>
            ) : (
                <>
                    <div className="td-status-history-disclaimer">
                        <Info size={14} className="inline mr-1" /> Derived from task status (no real events yet)
                    </div>
                    <DerivedTimeline task={task} />
                </>
            )}
        </div>
    );
}

/** Status-derived timeline when no real events are available */
function DerivedTimeline({ task }: { task: Task }) {
    const events: Array<{ time: string; badge: string; badgeClass: string; text: string }> = [];

    if (task.started_at) {
        events.push({ time: formatEventTime(task.started_at), badge: 'Started', badgeClass: 'td-event-started', text: 'Task execution began' });
    }

    const statusEvents: Record<string, { badge: string; badgeClass: string; text: string; useTime?: string }> = {
        'waiting': { badge: 'Waiting', badgeClass: 'td-event-waiting', text: 'Waiting for upstream dependencies' },
        'deps_ready': { badge: 'Ready', badgeClass: 'td-event-ready', text: 'Dependencies satisfied, queued for execution' },
        'running': { badge: 'Running', badgeClass: 'td-event-running', text: 'Task is currently executing' },
        'success': { badge: 'Success', badgeClass: 'td-event-success', text: 'Task completed successfully', useTime: task.finished_at },
        'succeeded': { badge: 'Success', badgeClass: 'td-event-success', text: 'Task completed successfully', useTime: task.finished_at },
        'failed': { badge: 'Failed', badgeClass: 'td-event-failed', text: serializeErrorForDisplay(task.error ?? null) || 'Task execution failed', useTime: task.finished_at },
        'skipped': { badge: 'Skipped', badgeClass: 'td-event-skipped', text: 'Task was skipped', useTime: task.finished_at },
        'upstream_failed': { badge: 'Upstream Failed', badgeClass: 'td-event-failed', text: 'An upstream dependency failed', useTime: task.finished_at },
        'stopped': { badge: 'Stopped', badgeClass: 'td-event-stopped', text: 'Task was manually stopped', useTime: task.finished_at },
        'aborted': { badge: 'Aborted', badgeClass: 'td-event-aborted', text: 'Task was aborted due to pipeline failure', useTime: task.finished_at },
        'waiting_paused': { badge: 'Paused', badgeClass: 'td-event-waiting', text: 'Pipeline is paused' },
        'waiting_decision': { badge: 'Decision', badgeClass: 'td-event-waiting', text: 'Awaiting manual decision' },
    };

    const evt = statusEvents[task.status];
    if (evt) {
        events.push({ time: evt.useTime ? formatEventTime(evt.useTime) : 'now', badge: evt.badge, badgeClass: evt.badgeClass, text: evt.text });
    }

    return (
        <div className="td-status-history-events">
            {events.map((e, idx) => (
                <div key={idx} className="td-status-event">
                    <span className="td-event-time">{e.time}</span>
                    <span className={`td-event-badge ${e.badgeClass}`}>{e.badge}</span>
                    <span className="td-event-text">{e.text}</span>
                </div>
            ))}
        </div>
    );
}

// =============================================================================
// Actions Tab
// =============================================================================

interface ActionsTabProps {
    task: Task;
    upstreamCount: number;
    downstreamCount: number;
    onAction?: (action: string, taskName?: string) => void;
    onRunAction?: (action: string, task: Task) => void;
    onClose: () => void;
}

interface OutputTabProps {
    input: unknown;
    output: unknown;
    truncated: boolean;
    loading: boolean;
    loaded: boolean;
    /** This task's per-run status — threaded to OutputCard so it can gate
     * the date-scoped canonical-row read on settled state (see the CLAUDE.md
     * rule about date-scoped canonical DDB rows). */
    taskStatus: string;
    /** run_id stamped on the canonical output# row by the run_task execution that wrote it. */
    outputRowRunId: string | null;
    /** run_id stamped on the input# row by Save_Input_Record. */
    inputRowRunId: string | null;
    /** The task row's run_task_helper_arn, which run_task writes when it starts
     * the work. Row-run-ids that don't match belong to a prior same-date run
     * and should suppress the canonical-row read. */
    expectedRunId: string | null;
}

// =============================================================================
// Output Tab helpers — per-upstream marker interpretation (see ADR-123 §5)
// =============================================================================

export function formatBytes(n: number): string {
    if (!Number.isFinite(n) || n < 0) return '0B';
    if (n < 1024) return `${n}B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)}KB`;
    return `${(n / (1024 * 1024)).toFixed(1)}MB`;
}

/**
 * Heuristic: is `output` the wrapper's AWS API response (Glue JobRunId,
 * Batch JobId, ECS Tasks list, Athena QueryExecution, EMR Step, child SFN
 * ExecutionArn) rather than real user data?
 *
 * Service tasks (Glue/ECS/Batch/EMR/Athena) store the AWS response as
 * `result` unless the job code calls xcom.push() with the real output.
 * This detection lets us surface a Console banner pointing at the fix.
 *
 * Two key sets:
 *   FLAT_METADATA_KEYS — services whose response has the id at top level
 *     (Glue: {JobRunId, ...}, Batch: {JobId, ...}, child SFN: {ExecutionArn, ...}).
 *   WRAPPED_METADATA_KEYS — services whose response wraps the id inside
 *     a single named key (Athena: {QueryExecution: {QueryExecutionId, ...}},
 *     ECS: {Tasks: [...], Failures: [...]}, EMR: {Step: {Id, ...}}). Missing
 *     these was a 1.0.0 bug — the Athena user reported no banner ever fires.
 *
 * Coupled with backend wrapper response shapes — see
 * `tests/sdk/test_xcom_coupled_constants_parity.py::TestAwsMetadataDetector`
 * for the parity gate that pins each service integration's response
 * against this detector.
 */
const FLAT_METADATA_KEYS = new Set([
    'JobRunId',      // Glue: startJobRun.sync
    'TaskArn',       // (legacy — real ECS response uses Tasks[])
    'JobId',         // Batch: submitJob.sync
    'ExecutionArn',  // child SFN: startExecution.sync
]);
const WRAPPED_METADATA_KEYS = new Set([
    'QueryExecution', // Athena: startQueryExecution.sync → {QueryExecution: {...}}
    'Tasks',          // ECS:    runTask.sync            → {Tasks: [...], Failures: [...]}
    'Step',           // EMR:    addStep.sync-ish        → {Step: {Id, ...}}
]);

export function looksLikeAwsMetadata(output: unknown): boolean {
    if (!output || typeof output !== 'object' || Array.isArray(output)) return false;
    const obj = output as Record<string, unknown>;
    const keys = Object.keys(obj);
    // Response shapes are always small (id + a handful of metadata fields).
    // Cap at 6 keys — wide enough for real responses (Glue emits ~5), narrow
    // enough that a large real user output isn't misclassified.
    if (keys.length === 0 || keys.length > 6) return false;
    if (keys.some(k => FLAT_METADATA_KEYS.has(k))) return true;
    if (keys.some(k => WRAPPED_METADATA_KEYS.has(k))) return true;
    return false;
}

// Card-body renderers ----------------------------------------------------
// Kept small + declarative so every UpstreamDep branch shares the same
// wrapper shell (left-stripe + header + optional expandable body). Adding a
// new state = add a case, not another divergent full-bleed banner.

type DepVariant = 'success' | 'error' | 'warn' | 'muted' | 'manual';

interface DepCardProps {
    name: string;
    /** Card-frame variant — sets the left-stripe colour (semantic: what class
     * of thing happened). For manual resolutions this is always 'manual'
     * regardless of the underlying outcome, so the blue stripe consistently
     * signals human intervention. */
    variant: DepVariant;
    icon: React.ComponentType<{ size?: number }>;
    primaryBadge: string;
    /** Colour of the primary badge. Defaults to `variant` so single-purpose
     * cards (success/error/warn/muted) stay consistent; the manual variant
     * overrides this via ``primaryBadgeVariant`` so the badge reflects the
     * real outcome (green/red/muted) instead of the blue "manual" stripe
     * colour — see OutputCard for the same pattern. */
    primaryBadgeVariant?: 'success' | 'error' | 'warn' | 'muted' | 'manual';
    /** Optional second badge (used for the 'manual' chip alongside the resolved status). */
    manualBadge?: string;
    /** Optional inline sub-line under the header (short human summary, e.g. manual reason). */
    subline?: React.ReactNode;
    /** Optional expandable body (shown when the user opens the card). */
    body?: React.ReactNode;
}

function DepCard({
    name, variant, icon: Icon, primaryBadge,
    primaryBadgeVariant, manualBadge, subline, body,
}: DepCardProps) {
    const classes = `td-upstream-dep td-upstream-dep--${variant}`;
    const primaryClass = `td-status-badge td-status-badge--${primaryBadgeVariant ?? variant}`;
    // Only render as <details> when there's actually something to expand.
    // Otherwise a chevron on a card with no expandable body would be a UI lie.
    if (!body) {
        return (
            <div className={classes}>
                <div className="td-upstream-dep-header">
                    <Icon size={14} />
                    <strong>{name}</strong>
                    {subline && <span className="td-upstream-dep-subline">{subline}</span>}
                    <div className="td-upstream-dep-badges">
                        {manualBadge && (
                            <span className="td-status-badge td-status-badge--manual">{manualBadge}</span>
                        )}
                        <span className={primaryClass}>{primaryBadge}</span>
                    </div>
                </div>
            </div>
        );
    }
    return (
        <details className={classes}>
            <summary>
                <Icon size={14} />
                <strong>{name}</strong>
                {subline && <span className="td-upstream-dep-subline">{subline}</span>}
                <div className="td-upstream-dep-badges">
                    {manualBadge && (
                        <span className="td-status-badge td-status-badge--manual">{manualBadge}</span>
                    )}
                    <span className={primaryClass}>{primaryBadge}</span>
                </div>
            </summary>
            <div className="td-upstream-dep-body">{body}</div>
        </details>
    );
}

/**
 * Render a single upstream dependency entry from `event.upstream[X]`.
 * All branches route through DepCard so every state uses the same unified
 * left-stripe card shape — no full-bleed banners. Manual resolutions
 * (mark_success / skip / fail / stop via UI) get their own blue variant with
 * a "Marked X by <operator> — <reason>" summary so downstream operators can
 * tell organic outcomes from human overrides at a glance.
 */
function UpstreamDep({ name, entry }: { name: string; entry: unknown }) {
    // Malformed entry — surface visibly so a producer bug isn't hidden.
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)) {
        return (
            <DepCard
                name={name}
                variant="warn"
                icon={AlertTriangle}
                primaryBadge="malformed"
                subline="Expected {status, output}"
                body={<CollapsibleJsonBlock value={entry} ariaLabel={`${name} raw entry`} />}
            />
        );
    }

    const e = entry as { status?: string; output?: unknown };
    const status = e.status ?? 'unknown';
    const output = e.output;
    const outputIsObj = output !== null && typeof output === 'object' && !Array.isArray(output);
    const outputAsRec = outputIsObj ? (output as Record<string, unknown>) : null;

    // Manual resolution — takes precedence over status because the marker is
    // written for every manual action; the human intervention is the story.
    //
    // Backend writes DDB `status` = action_name on the output# row (see
    // console_api/routes/tasks.py::_write_synthetic_output_marker), so
    // event.upstream[X].status is the RAW action ('mark_success' / 'skip' /
    // 'fail' / 'stop'). We route it through statusForResolution to get a
    // user-friendly label ('success' / 'skipped' / 'failed' / 'stopped') that
    // matches what OutputCard renders — the "applied identically" contract.
    const manual = detectManualResolution(output);
    if (manual) {
        return (
            <DepCard
                name={name}
                variant="manual"
                icon={Wrench}
                primaryBadge={statusForResolution(manual.resolution)}
                primaryBadgeVariant={variantForResolution(manual.resolution)}
                manualBadge={`manual: ${manual.resolution}`}
                subline={formatManualResolution(manual)}
                body={<CollapsibleJsonBlock value={output} ariaLabel={`${name} raw marker`} />}
            />
        );
    }

    // Missing dep — Get_Dep_Output writes status=unknown when the DDB row is absent.
    if (status === 'unknown') {
        return (
            <DepCard
                name={name}
                variant="warn"
                icon={AlertTriangle}
                primaryBadge="no output"
                subline="Task may have been skipped, failed, or hasn’t run yet for this date."
            />
        );
    }

    // Non-success status (skipped/failed/aborted) — status is the story;
    // output (if any) is available on expand for debugging.
    if (status !== 'success') {
        return (
            <DepCard
                name={name}
                variant="error"
                icon={XCircle}
                primaryBadge={status}
                body={
                    output !== undefined && output !== null
                        ? <CollapsibleJsonBlock value={output} ariaLabel={`${name} output`} />
                        : undefined
                }
            />
        );
    }

    // Truncated — output was too large for inline injection.
    if (outputAsRec && outputAsRec._truncated) {
        const size = typeof outputAsRec._size === 'number' ? outputAsRec._size : 0;
        return (
            <DepCard
                name={name}
                variant="warn"
                icon={AlertTriangle}
                primaryBadge="truncated"
                subline={
                    <>
                        {formatBytes(size)} — fetch via{' '}
                        <code>xcom.get(event, &quot;{name}&quot;)</code>
                    </>
                }
            />
        );
    }

    // S3 Claim Check pointer — producer offloaded, xcom.get()/pull() resolves.
    if (outputAsRec && typeof outputAsRec._s3_ref === 'string') {
        return (
            <DepCard
                name={name}
                variant="muted"
                icon={Database}
                primaryBadge="s3-ref"
                subline={<code>{outputAsRec._s3_ref}</code>}
            />
        );
    }

    // Organic success — expandable pretty JSON.
    return (
        <DepCard
            name={name}
            variant="success"
            icon={CheckCircle2}
            primaryBadge="success"
            body={<CollapsibleJsonBlock value={output} ariaLabel={`${name} output`} />}
        />
    );
}

function InputSection({
    input, taskStatus, inputRowRunId, expectedRunId,
}: {
    input: unknown; taskStatus: string;
    inputRowRunId: string | null; expectedRunId: string | null;
}) {
    // Input-row gate for the date-scoped canonical `input#` row (CLAUDE.md
    // rule #30, refined for the input side).
    //
    // Save_Input_Record fires EARLY in the wrapper (before task execution),
    // so as soon as this run reaches `running` the row is already populated
    // with THIS run's snapshot — showing it is correct. Contrast with
    // OutputCard: the result field is only written at Save_Success (end),
    // so output is only authoritative post-settlement.
    //
    // The definitive test is whether the row's run_id matches this run's
    // helper ARN. Task status is only a fallback signal for when the ARN
    // isn't yet available.
    const rowBelongsToThisRun = Boolean(
        inputRowRunId && expectedRunId && inputRowRunId === expectedRunId
    );
    const rowFromPriorRun = Boolean(
        inputRowRunId && (
            (expectedRunId && inputRowRunId !== expectedRunId) ||
            (!expectedRunId)  // cascade/auto-skip — settled without wrapper
        )
    );
    // "Pre-run" = task hasn't started executing yet (row not written by
    // this run and status is not one that implies execution). Used only
    // when run_id comparison can't decide (both sides null).
    const isPreRun = !TASK_SETTLED_STATUSES.includes(taskStatus)
        && taskStatus !== 'running';

    if (input === null || input === undefined) {
        return (
            <div className="td-tab-empty td-tab-empty--inline">
                <Database size={14} /> No input recorded (upstream data + run variables).
            </div>
        );
    }
    // Stale-from-prior-run takes precedence — content exists but wasn't
    // written by this run, so we must not attribute it to this task.
    if (rowFromPriorRun) {
        return (
            <div className="td-tab-empty td-tab-empty--inline">
                <Database size={14} />
                <span>
                    Input snapshot belongs to a different run of this task on
                    the same date. This run&apos;s task settled without populating
                    the canonical input record (e.g. resolved via UI before the
                    wrapper started).
                </span>
            </div>
        );
    }
    // Row hasn't been written by this run yet AND task hasn't reached a
    // state that implies execution. (For `running` + row-matches-this-run,
    // both conditions are false → we fall through and render normally.)
    if (!rowBelongsToThisRun && isPreRun) {
        return (
            <div className="td-tab-empty td-tab-empty--inline">
                <Database size={14} />
                <span>
                    Input snapshot will appear once the task starts running
                    {taskStatus ? <> (current status: <code>{taskStatus}</code>)</> : null}
                    . The record for this date may still hold a prior run&apos;s data.
                </span>
            </div>
        );
    }
    if (typeof input !== 'object' || Array.isArray(input)) {
        return <CollapsibleJsonBlock value={input} ariaLabel="Task input" />;
    }
    const inp = input as Record<string, unknown>;

    // Pre-1.0.0 wholesale-omission marker: shows up only on legacy pipelines
    // that haven't produced a new-shape run yet.
    if (inp._upstream_omitted) {
        const size = typeof inp._size === 'number' ? inp._size : 0;
        return (
            <div className="td-banner td-banner--warn">
                <AlertTriangle size={14} />
                <div>
                    Upstream data was <strong>{formatBytes(size)}</strong> — too large for the
                    legacy Console preview (pre-1.0.0 pipelines share a 25KB budget between
                    result and task_input). The task received the full data at runtime.
                    Re-deploy this pipeline to store task_input in the new separate record
                    (~380KB budget).
                </div>
            </div>
        );
    }

    const variables = (inp.variables && typeof inp.variables === 'object')
        ? inp.variables as Record<string, unknown>
        : {};
    const upstream = (inp.upstream && typeof inp.upstream === 'object')
        ? inp.upstream as Record<string, unknown>
        : {};
    const hasVars = Object.keys(variables).length > 0;
    const hasUpstream = Object.keys(upstream).length > 0;

    if (!hasVars && !hasUpstream) {
        return (
            <div className="td-tab-empty td-tab-empty--inline">
                <Database size={14} /> No upstream or variables recorded.
            </div>
        );
    }

    return (
        <div className="td-input-section">
            {hasVars && (
                <CollapsibleSection
                    label="Variables"
                    count={Object.keys(variables).length}
                    defaultOpen={false}
                    copyValue={variables}
                >
                    <CollapsibleJsonBlock value={variables} ariaLabel="Task variables" />
                </CollapsibleSection>
            )}
            {hasUpstream && (
                <CollapsibleSection
                    label="Upstream"
                    count={Object.keys(upstream).length}
                    defaultOpen={true}
                    copyValue={upstream}
                >
                    {Object.entries(upstream).map(([dep, entry]) => (
                        <UpstreamDep key={dep} name={dep} entry={entry} />
                    ))}
                </CollapsibleSection>
            )}
        </div>
    );
}

function OutputSection({
    output, truncated, taskStatus, outputRowRunId, expectedRunId,
}: {
    output: unknown; truncated: boolean; taskStatus: string;
    outputRowRunId: string | null; expectedRunId: string | null;
}) {
    return (
        <OutputCard
            output={output}
            truncated={truncated}
            awsMetadata={output !== null && output !== undefined && looksLikeAwsMetadata(output)}
            taskStatus={taskStatus}
            outputRowRunId={outputRowRunId}
            expectedRunId={expectedRunId}
        />
    );
}

function OutputTab({
    input, output, truncated, loading, loaded, taskStatus,
    outputRowRunId, inputRowRunId, expectedRunId,
}: OutputTabProps) {
    if (loading) {
        return <div className="td-tab-empty"><Hourglass size={16} /> Loading…</div>;
    }
    if (!loaded) {
        return <div className="td-tab-empty"><Database size={16} /> Open to load input and output.</div>;
    }
    return (
        <div className="td-output-tab">
            <InputSection
                input={input}
                taskStatus={taskStatus}
                inputRowRunId={inputRowRunId}
                expectedRunId={expectedRunId}
            />
            <OutputSection
                output={output}
                truncated={truncated}
                taskStatus={taskStatus}
                outputRowRunId={outputRowRunId}
                expectedRunId={expectedRunId}
            />
        </div>
    );
}

function ActionsTab({ task, upstreamCount, downstreamCount, onAction, onRunAction, onClose }: ActionsTabProps) {
    const openBackfillModal = useAppStore((s) => s.openBackfillModal);
    return (
        <div className="actions-tab-content">
            {/* Task State Actions */}
            <div className="action-group">
                <div className="action-group-title">Task Control</div>
                <div className="action-buttons">
                    {(task.status === 'waiting_decision' || task.status === 'failed' || task.status === 'waiting' || (task.status === 'running' && task.error)) && (
                        <button className="action-btn warning" onClick={() => onAction?.('skip')}>
                            <span className="action-btn-icon"><SkipForward size={18} /></span>
                            <span className="action-btn-text">
                                <strong>Skip Task</strong>
                                <small>Mark as complete, trigger dependents</small>
                            </span>
                        </button>
                    )}
                    {(task.status === 'waiting_decision' || (task.status === 'running' && task.error)) && (
                        <button className="action-btn danger" onClick={() => onAction?.('fail')}>
                            <span className="action-btn-icon"><XCircle size={18} /></span>
                            <span className="action-btn-text">
                                <strong>Mark Failed</strong>
                                <small>Fail this task and pipeline</small>
                            </span>
                        </button>
                    )}
                    {(task.status === 'waiting_decision' || task.status === 'running' || task.status === 'waiting' || task.status === 'stopped' || task.status === 'failed') && (
                        <button className="action-btn success" onClick={() => onAction?.('success')}>
                            <span className="action-btn-icon"><CheckCircle2 size={18} /></span>
                            <span className="action-btn-text">
                                <strong>Mark Successful</strong>
                                <small>Force complete if work done</small>
                            </span>
                        </button>
                    )}
                    {((task.status === 'running' && !task.error) || task.status === 'waiting_decision') && (
                        <button className="action-btn secondary" onClick={() => onAction?.('stop')}>
                            <span className="action-btn-icon"><StopCircle size={18} /></span>
                            <span className="action-btn-text">
                                <strong>Stop Task</strong>
                                <small>Stop execution (can restart later)</small>
                            </span>
                        </button>
                    )}
                    {(TASK_SETTLED_STATUSES.includes(task.status) || task.status === 'waiting_decision') && (
                        <button className="action-btn primary" onClick={() => onAction?.('restart')}>
                            <span className="action-btn-icon"><RotateCcw size={18} /></span>
                            <span className="action-btn-text">
                                <strong>Restart Task</strong>
                                <small>Run this task again</small>
                            </span>
                        </button>
                    )}
                </div>
            </div>
            
            {/* Run Actions */}
            <div className="action-group">
                <div className="action-group-title">Pipeline Run</div>
                <div className="action-buttons">
                    <button className="action-btn" onClick={() => { onClose(); onRunAction?.('toHere', task); }}>
                        <span className="action-btn-icon"><Target size={18} /></span>
                        <span className="action-btn-text">
                            <strong>Run to Here</strong>
                            <small>Run this + {upstreamCount} upstream tasks</small>
                        </span>
                    </button>
                    <button className="action-btn" onClick={() => { onClose(); onRunAction?.('fromHere', task); }}>
                        <span className="action-btn-icon"><Play size={18} /></span>
                        <span className="action-btn-text">
                            <strong>Run from Here</strong>
                            <small>Run this + {downstreamCount} downstream tasks</small>
                        </span>
                    </button>
                    <button className="action-btn" onClick={() => { onClose(); onRunAction?.('onlyThis', task); }}>
                        <span className="action-btn-icon"><CircleDot size={18} /></span>
                        <span className="action-btn-text">
                            <strong>Run Only This</strong>
                            <small>Run just this task, skip others</small>
                        </span>
                    </button>
                </div>
            </div>

            {/* Backfill Actions (v0.78+, ADR #51) — Team-only paid surface, same
                gate as the pipeline Backfill button. Hidden in the free (OSS) build. */}
            {paidSurface.BackfillNavTab && (
            <div className="action-group">
                <div className="action-group-title">Backfill</div>
                <div className="action-buttons">
                    <button
                        className="action-btn"
                        onClick={() => {
                            onClose();
                            openBackfillModal({
                                origin: 'task-detail',
                                target: { type: 'pipeline', name: task.pipeline_name },
                                tasks: [task.task_name],
                            });
                        }}
                    >
                        <span className="action-btn-icon"><Rocket size={18} /></span>
                        <span className="action-btn-text">
                            <strong>Backfill This Task</strong>
                            <small>Run this task across a date range</small>
                        </span>
                    </button>
                </div>
            </div>
            )}
        </div>
    );
}

export default TaskDetailModal;
