"use client"

import * as React from "react"
import { ArrowDown, ChevronDown, CircleAlert, Loader2, WifiOff } from "lucide-react"
import { toast } from "sonner"

import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible"
import { Marker, MarkerContent, MarkerIcon } from "@/components/ui/marker"
import { ScrollArea } from "@/components/ui/scroll-area"
import { createClientId } from "@/lib/id"
import { isApiError } from "@/lib/api/errors"
import { cn } from "@/lib/utils"
import { CliUpdatePrompt } from "@/components/cli-update-prompt"
import { dashboardApi } from "@/features/dashboard/api"
import type {
  Notice,
  ProtocolCapabilitySet,
  ProtocolEventEnvelope,
  ProtocolModelCatalog,
  ProtocolPermissionCatalog,
  RuntimeCommand,
  RuntimeStatusValue,
  SessionLocalTimelineState,
  SessionSnapshotResponse,
  SessionRuntimeState,
  SessionView,
  TimelineItem,
} from "@/features/dashboard/types"
import { useTranslations } from "next-intl"
import { InteractionCard, NotificationCard } from "@/components/session/session-approval-card"
import { SessionSkeleton, SessionSkeletonInline } from "@/components/session/session-skeleton"
import { OpenCodePreviewProvider, OpenCodeTimelineEntry as TimelineEntry } from "@/components/session/opencode-preview-view"
import { TurnActions, type TurnAction } from "@/components/session/turn-actions"
import {
  JsonBlock,
  timelineItemStatusIsActive,
  ToolMarkerRowContent,
} from "@/components/session/session-tool-cards"
import { timelineRunCounts } from "@/components/session/timeline-summary"
import { needsOlderTimelinePage } from "@/components/session/timeline-autofill"
import { createTimelineScrollFollow } from "@/components/session/timeline-scroll-follow"
import { createSessionEventBuffer, sessionEventBufferHasRoom } from "@/components/session/session-event-buffer"
import { useSessionRemoteState } from "@/components/session/use-session-remote-state"
import {
  OpenCodePreviewOwner,
  prepareOpenCodePreviewObservations,
  type OpenCodePreviewObservation,
  type OpenCodePreviewView,
} from "@/components/session/opencode-preview-owner"
import { nativeSelectionState } from "@/components/session/opencode-selections"
import { confirmedOpenCodeActions, useOpenCodeCapabilities } from "@/components/session/use-opencode-capabilities"
import { CAPABILITY, capabilityIsUsable } from "@/components/session/capabilities"
import { CodexQuestionCard, CodexReplyContext } from "@/components/session/codex-question-card"
import { openCodexQuestions, replyAccepted, type CodexDraftStore } from "@/components/session/codex-questions"
import { LastMessageEditContext, useLastMessageEdit } from "@/components/session/last-message-edit"
import { SessionComposer, type AttachedFile } from "@/components/session/session-composer"
import { sessionMessageAction, type SessionMessageAction } from "@/components/session/session-message-action"
import {
  acceptSessionEventId,
  bufferedEventsAfterLiveCapabilityRead,
  drainSessionEventBuffer,
  mergeEffectiveCapabilities,
  SessionEventSequenceCursor,
  settleSessionEventRecovery,
  sessionEventUsesDurableEventIdDedup,
  stableStringify,
  type ReceivedSessionEvent,
} from "@/components/session/session-event-state"
import {
  buildOptimisticUserMessage,
  isOptimisticTimelineItem,
  markOptimisticItemFailed,
  mergeTimelineItems,
  mergeTimelineSnapshot,
  preserveOptimisticItems,
  timelineClientMessageId,
} from "@/components/session/optimistic-timeline"
import { nextTimelineResetVersion } from "@/components/session/session-review-history"
import { buildTurnReviewDisplay, type SessionReviewTarget } from "@/components/session/session-review-model"
import { SessionReviewCard } from "@/components/session/session-review-card"
import { SessionReviewTag } from "@/components/session/session-review-tag"
import { isVisibleTimelineItem, messageText, runtimeLabel, textOf } from "@/components/session/session-utils"
import { stripInjectedAttachmentMentions } from "@/features/dashboard/attachments"
import { sessionRuntimeId, sessionRuntimeType } from "@/features/dashboard/runtime-instances"
import { useWorkspace } from "@/components/workspace-context"

type SessionDetailProps = {
  codexDrafts: CodexDraftStore
  token: string
  sessionId: string
  fallbackSession: SessionView | null
  connectorDeviceOs?: string | null
  onOpenReview?: (target?: SessionReviewTarget) => void
  onSessionUpdated?: (session: SessionView) => void
  onMemorySnapshotUpdated?: (snapshot: SessionMemorySnapshot | null) => void
  onStreamProgress?: (sessionId: string, nextSeq: number | null) => void
}

export type SessionMemorySnapshot = {
  session: SessionView
  state?: SessionRuntimeState | null
  items: TimelineItem[]
  notices: Notice[]
  nextSeq: number
  hasMore: boolean
  timelineResetVersion: number
  serverTime: string
  pendingInteractionCount: number
}

type SessionRemoteState = {
  session: SessionView
  state?: SessionRuntimeState | null
  items: TimelineItem[]
  notices: Notice[]
  nextSeq: number
  hasMore: boolean
  timelineResetVersion: number
  serverTime: string
  eventCursor: string
  effectiveCapabilities: ProtocolCapabilitySet | null
  catalogs: {
    model?: ProtocolModelCatalog
    permission?: ProtocolPermissionCatalog
    [key: string]: unknown
  }
  // Local ephemeral overlay, deliberately absent from SessionMemorySnapshot.
  openCodePreview?: OpenCodePreviewView | null
}

type PreviewAttempt = { owner: OpenCodePreviewOwner | null }
type PreviewLifecycle = {
  sessionId: string
  capture: () => PreviewAttempt | null
  cold: (attempt: PreviewAttempt | null, before: SessionRemoteState, next: SessionRemoteState, items: TimelineItem[]) => SessionRemoteState
  scheduled: () => void
}

function remoteStateFromOptimisticState(optimisticState: SessionLocalTimelineState): SessionRemoteState {
  return {
    ...optimisticState,
    notices: optimisticState.notices ?? [],
    timelineResetVersion: 0,
    eventCursor: `seq:${optimisticState.nextSeq}`,
    effectiveCapabilities: null,
    catalogs: {},
  }
}

const INITIAL_TIMELINE_LIMIT = 100
const TIMELINE_PAGE_LIMIT = 100
const LOAD_OLDER_SCROLL_THRESHOLD = 96
const SCROLL_TO_BOTTOM_PRUNE_DISTANCE = 180
const INITIAL_SCROLL_LAYOUT_QUIET_MS = 120
const INITIAL_SCROLL_LAYOUT_FALLBACK_MS = 900
const SCROLL_TO_BOTTOM_PRUNE_CHECK_MS = 120
const COMMAND_QUERY_DEBOUNCE_MS = 120
const COMPOSER_DRAFT_STORAGE_PREFIX = "agents-anywhere.sessionComposerDraft.v1."
type ComposerDraftState = {
  sessionId: string
  value: string
  command?: { runtimeId: string; clientCommandId: string }
  submission?: { action: SessionMessageAction; clientMessageId: string; fileIds: string[]; selections?: Record<string, string> }
}
type SessionSourceErrorCode =
  | "session_archived"
  | "session_unavailable"
  | "session_deleted"
  | "session_missing"

async function loadInitialSessionState(
  token: string,
  sessionId: string,
  options: { reason?: string } = {},
): Promise<{ canonical: SessionRemoteState; rawItems: TimelineItem[] }> {
  const reason = options.reason ?? "session-detail.initial-load"
  const snapshot = await dashboardApi.getSessionSnapshot(token, sessionId, INITIAL_TIMELINE_LIMIT, {
    reason,
  })
  const state = sessionStateFromSnapshot(snapshot)
  console.info("[session_status_trace]", {
    layer: "frontend-snapshot",
    reason,
    sessionId,
    sessionStatus: state.session.status,
    runtimeStatus: state.state?.status ?? null,
    effectiveStatus: effectiveRuntimeStatus(state.state, state.session),
    sessionUpdatedSeq: state.session.updatedSeq,
    runtimeUpdatedSeq: state.state?.updatedSeq ?? null,
    runtimeSource: state.state?.metadata?.source ?? null,
    eventCursor: state.eventCursor,
  })
  return { canonical: state, rawItems: snapshot.timeline.items }
}

function sessionStateFromSnapshot(snapshot: SessionSnapshotResponse): SessionRemoteState {
  return {
    session: snapshot.session,
    state: snapshot.state ?? null,
    items: mergeTimelineItems([], snapshot.timeline.items),
    notices: snapshot.notices,
    nextSeq: snapshot.timeline.nextSeq,
    hasMore: snapshot.timeline.hasMore,
    timelineResetVersion: 0,
    serverTime: snapshot.serverTime,
    eventCursor: snapshot.eventCursor,
    effectiveCapabilities: snapshot.effectiveCapabilities,
    catalogs: snapshot.catalogs ?? {},
  }
}

function mergeSessionSnapshot(
  current: SessionRemoteState,
  incoming: SessionRemoteState,
): SessionRemoteState {
  const timeline = mergeTimelineSnapshot(
    current.items,
    current.nextSeq,
    incoming.items,
    incoming.nextSeq,
  )
  return {
    ...incoming,
    items: timeline.items,
    nextSeq: timeline.nextSeq,
    timelineResetVersion: nextTimelineResetVersion(current.timelineResetVersion, true),
    eventCursor: incoming.nextSeq >= current.nextSeq
      ? incoming.eventCursor
      : current.eventCursor,
  }
}

function nextOptimisticRuntimeState(
  state: SessionRuntimeState | null | undefined,
  session: SessionView,
  status: SessionRuntimeState["status"],
): SessionRuntimeState {
  const now = new Date().toISOString()
  return {
    sessionId: session.id,
    runtime: session.runtime,
    runtimeId: sessionRuntimeId(session),
    runtimeType: sessionRuntimeType(session),
    externalSessionId: session.externalSessionId,
    status,
    selections: state?.selections ?? {},
    statusReason: state?.statusReason ?? null,
    error: state?.error ?? null,
    metadata: state?.metadata ?? {},
    updatedSeq: state?.updatedSeq ?? session.updatedSeq,
    createdAt: state?.createdAt ?? now,
    updatedAt: now,
  }
}

function selectionPatchFromComposerSelections(
  current: Record<string, string | null>,
  selections: { model?: string; permission?: string; agent?: string },
): Record<string, string> {
  const patch: Record<string, string> = {}
  if (selections.agent && selections.agent !== current.agent) patch.agent = selections.agent
  if (selections.model && selections.model !== current.model) {
    patch.model = selections.model
  }
  if (selections.permission && selections.permission !== current.permission) {
    patch.permission = selections.permission
  }
  return patch
}

function runtimeStateWithSelections(
  state: SessionRuntimeState | null | undefined,
  session: SessionView,
  selections: Record<string, string | null>,
): SessionRuntimeState {
  const nextState = nextOptimisticRuntimeState(state, session, state?.status ?? "idle")
  return {
    ...nextState,
    selections: {
      ...nextState.selections,
      ...selections,
    },
  }
}

function runtimeStateWithSelectionResult(
  state: SessionRuntimeState | null | undefined,
  session: SessionView,
  selectionPatch: Record<string, string | null>,
  resultState: SessionRuntimeState | null | undefined,
): SessionRuntimeState {
  const nextState = state ?? resultState
  return runtimeStateWithSelections(nextState, session, {
    ...selectionPatch,
    ...(resultState?.selections ?? {}),
  })
}

function runtimeStateWithSelectionRollback(
  state: SessionRuntimeState | null | undefined,
  session: SessionView,
  previousSelections: Record<string, string | null>,
  selectionPatch: Record<string, string | null>,
): SessionRuntimeState {
  const nextState = nextOptimisticRuntimeState(state, session, state?.status ?? "idle")
  const selections = { ...nextState.selections }
  for (const key of Object.keys(selectionPatch)) {
    if (Object.hasOwn(previousSelections, key)) selections[key] = previousSelections[key] ?? null
    else delete selections[key]
  }
  return { ...nextState, selections }
}

function composerDraftStorageKey(sessionId: string): string {
  return `${COMPOSER_DRAFT_STORAGE_PREFIX}${sessionId}`
}

function readComposerDraft(sessionId: string): string {
  try {
    return window.localStorage.getItem(composerDraftStorageKey(sessionId)) ?? ""
  } catch {
    return ""
  }
}

function readComposerDraftState(sessionId: string): ComposerDraftState {
  const value = readComposerDraft(sessionId)
  try {
    const saved = JSON.parse(window.localStorage.getItem(`${composerDraftStorageKey(sessionId)}.submission`) ?? "null")
    if (saved?.value === value && saved.action === "command" && value.trimStart().startsWith("/") &&
      typeof saved.runtimeId === "string" && saved.runtimeId.trim() &&
      typeof saved.clientCommandId === "string" && /^[A-Za-z0-9_.-]{1,128}$/.test(saved.clientCommandId)) {
      return { sessionId, value, command: { runtimeId: saved.runtimeId, clientCommandId: saved.clientCommandId } }
    }
    if (saved?.value === value && (saved.action === "send" || saved.action === "steer") &&
      typeof saved.clientMessageId === "string" && Array.isArray(saved.fileIds) &&
      saved.fileIds.every((id: unknown) => typeof id === "string")) {
      const selections = saved.action === "send" && saved.selections && typeof saved.selections === "object"
        ? Object.fromEntries(Object.entries(saved.selections).filter(
            (pair): pair is [string, string] => ["model", "agent"].includes(pair[0]) && typeof pair[1] === "string",
          )) : null
      return { sessionId, value, submission: {
        action: saved.action, clientMessageId: saved.clientMessageId, fileIds: saved.fileIds,
        ...(selections ? { selections } : {}),
      } }
    }
  } catch { /* Missing or invalid retry metadata is not a saved submission. */ }
  return { sessionId, value }
}

function writeComposerDraft(
  sessionId: string,
  value: string,
  submission?: ComposerDraftState["submission"],
  command?: ComposerDraftState["command"],
) {
  try {
    const key = composerDraftStorageKey(sessionId)
    if (value) window.localStorage.setItem(key, value)
    else window.localStorage.removeItem(key)
    const intent = command ? { action: "command", ...command } : submission
    if (intent) window.localStorage.setItem(`${key}.submission`, JSON.stringify({ value, ...intent }))
    else window.localStorage.removeItem(`${key}.submission`)
  } catch {
    // Draft persistence is best-effort; private contexts can still use the composer.
  }
}

export function SessionDetail({
  codexDrafts,
  token,
  sessionId,
  fallbackSession,
  connectorDeviceOs,
  onOpenReview,
  onSessionUpdated,
  onMemorySnapshotUpdated,
  onStreamProgress,
}: SessionDetailProps) {
  const tSession = useTranslations("dashboard.session")
  const tNew = useTranslations("dashboard.new")
  const tCommon = useTranslations("common")
  const {
    addOptimisticMessage,
    clearResolvedOptimisticMessages,
    composerInsertion,
    consumeComposerInsertion,
    getOptimisticItems,
    getOptimisticSessionState,
    isOptimisticSession,
    markOptimisticMessageFailed,
    replaceHome,
  } = useWorkspace()
  const initialOptimisticState = getOptimisticSessionState(sessionId)
  const [state, setState] = useSessionRemoteState<SessionRemoteState | null>(sessionId, () =>
    initialOptimisticState ? remoteStateFromOptimisticState(initialOptimisticState) : null,
  )
  const [loading, setLoading] = React.useState(() => !initialOptimisticState)
  const [error, setError] = React.useState<string | null>(null)
  const [sending, setSending] = React.useState(false)
  const messageInFlightRef = React.useRef(new Set<string>())
  const activeSessionIdRef = React.useRef(sessionId)
  activeSessionIdRef.current = sessionId
  const [interrupting, setInterrupting] = React.useState(false)
  const [takeoverBusy, setTakeoverBusy] = React.useState(false)
  const [resolvingNoticeId, setResolvingNoticeId] = React.useState<string | null>(null)
  const [resolvingActionId, setResolvingActionId] = React.useState<string | null>(null)
  const [showScrollBottom, setShowScrollBottom] = React.useState(false)
  const [loadingOlder, setLoadingOlder] = React.useState(false)
  const [pendingTakeover, setPendingTakeover] = React.useState<boolean | null>(null)
  const interactionTakeoverRef = React.useRef<{
    sessionId: string
    resolve: (confirmed: boolean) => void
  } | null>(null)
  const [sourceErrorCode, setSourceErrorCode] = React.useState<SessionSourceErrorCode | null>(null)
  const [commandQuery, setCommandQuery] = React.useState<string | null>(null)
  const [runtimeCommands, setRuntimeCommands] = React.useState<RuntimeCommand[]>([])
  const [commandsLoading, setCommandsLoading] = React.useState(false)
  const [commandsFailed, setCommandsFailed] = React.useState(false)
  const [commandsRevision, reloadCommands] = React.useReducer((n: number) => n + 1, 0)
  const [blockingInteractionStackHeight, setBlockingInteractionStackHeight] = React.useState(0)
  const [composerHeight, setComposerHeight] = React.useState(144)
  const [timelineGroupOpenByKey, setTimelineGroupOpenByKey] = React.useState<Record<string, boolean>>({})
  const [timelineItemOpenById, setTimelineItemOpenById] = React.useState<Record<string, boolean>>({})
  const [composerDraftState, setComposerDraftState] = React.useState<ComposerDraftState>(() => readComposerDraftState(sessionId))
  const timelineRef = React.useRef<HTMLDivElement | null>(null)
  const timelineContentRef = React.useRef<HTMLDivElement | null>(null)
  const composerContainerRef = React.useRef<HTMLDivElement | null>(null)
  const eventSequenceCursorRef = React.useRef<SessionEventSequenceCursor | null>(null)
  if (eventSequenceCursorRef.current === null) {
    eventSequenceCursorRef.current = new SessionEventSequenceCursor(
      sessionId,
      initialOptimisticState?.nextSeq ?? 0,
    )
  }
  const eventSequenceCursor = eventSequenceCursorRef.current
  const timelineFollowRef = React.useRef<ReturnType<typeof createTimelineScrollFollow> | null>(null)
  const initialScrollDoneRef = React.useRef(false)
  const loadingOlderRef = React.useRef(false)
  const previewLifecycleRef = React.useRef<PreviewLifecycle | null>(null)
  const pendingPrependScrollRestoreRef = React.useRef<{ scrollHeight: number; scrollTop: number } | null>(null)
  const initialScrollQuietTimerRef = React.useRef<number | null>(null)
  const initialScrollFallbackTimerRef = React.useRef<number | null>(null)
  const pruneAfterScrollTimerRef = React.useRef<number | null>(null)
  const pruneAfterScrollCleanupRef = React.useRef<(() => void) | null>(null)
  const streamConnectedRef = React.useRef(false)
  const catalogFetchKeyRef = React.useRef<string | null>(null)
  const selectionUpdateSeqRef = React.useRef(0)
  const selectionWritesRef = React.useRef(new Map<string, Promise<unknown>>())

  const session = state?.session ?? fallbackSession
  const runtimeState = state?.state ?? null
  const runtimeStatus = effectiveRuntimeStatus(runtimeState, session)
  const turnInProgress = runtimeStatus === "waiting"
    || runtimeStatus === "pending"
    || runtimeStatus === "running"
    || runtimeStatus === "stopping"
    || runtimeStatus === "waiting_approval"
  const previousStatusTraceRef = React.useRef<{
    sessionId: string
    sessionStatus: string
    runtimeStatus: string | null
    effectiveStatus: string
  } | null>(null)
  const sessionRuntime = session ? sessionRuntimeId(session) : null
  const sessionRuntimeScope = session
    ? { runtimeId: sessionRuntimeId(session), runtimeType: sessionRuntimeType(session) }
    : undefined
  const openCode = sessionRuntimeScope?.runtimeType === "opencode"
  const [selectionOwner, setSelectionOwner] = React.useState<string | null>(null)
  const recoverOpenCodeRef = React.useRef<((id: string) => void) | null>(null)
  const live = useOpenCodeCapabilities(
    token, sessionId, sessionRuntime, runtimeStatus,
    Boolean(openCode && session?.id === sessionId && session.takeover && !session.archived &&
      session.connectorStatus === "online" && !isOptimisticSession(sessionId) &&
      ["idle", "error", "running", "waiting_approval"].includes(runtimeStatus)),
    runtimeState?.metadata.processActive === true,
  )
  const effectiveCapabilities = openCode ? live.caps : state?.effectiveCapabilities ?? null
  const approvalBlocked = openCode && (session?.connectorStatus !== "online" || session.archived ||
    (session.takeover && !capabilityIsUsable(effectiveCapabilities, CAPABILITY.approveInteraction, sessionRuntimeScope)))
  // Notice cards disable actions on a non-null owner. An empty id matches no card or spinner.
  const noticeActionOwner = resolvingNoticeId ?? (approvalBlocked ? "" : null)
  const canUseModelCatalog = Boolean(
    sessionRuntime &&
      effectiveCapabilities &&
      capabilityIsUsable(effectiveCapabilities, CAPABILITY.modelCatalog, sessionRuntimeScope),
  )
  const canUsePermissionCatalog = Boolean(
    sessionRuntime &&
      effectiveCapabilities &&
      capabilityIsUsable(effectiveCapabilities, CAPABILITY.permissionCatalog, sessionRuntimeScope),
  )
  const commandSessionId = session?.id === sessionId &&
    (!openCode || capabilityIsUsable(effectiveCapabilities, CAPABILITY.commands, sessionRuntimeScope))
    ? session.id : null

  React.useEffect(() => {
    if (!session) return
    const next = {
      sessionId: session.id,
      sessionStatus: session.status,
      runtimeStatus: runtimeState?.status ?? null,
      effectiveStatus: runtimeStatus,
    }
    const previous = previousStatusTraceRef.current
    if (
      previous === null ||
      previous.sessionId !== next.sessionId ||
      previous.sessionStatus !== next.sessionStatus ||
      previous.runtimeStatus !== next.runtimeStatus ||
      previous.effectiveStatus !== next.effectiveStatus
    ) {
      console.info("[session_status_trace]", {
        layer: "frontend-render",
        sessionId: session.id,
        previous,
        next,
        sessionUpdatedSeq: session.updatedSeq,
        runtimeUpdatedSeq: runtimeState?.updatedSeq ?? null,
        runtimeSource: runtimeState?.metadata?.source ?? null,
        eventCursor: state?.eventCursor ?? null,
        serverTime: state?.serverTime ?? null,
      })
      previousStatusTraceRef.current = next
    }
  }, [runtimeState, runtimeStatus, session, state?.eventCursor, state?.serverTime])

  const composerDraft = composerDraftState.sessionId === sessionId ? composerDraftState.value : ""
  const isLocalOptimisticSession = isOptimisticSession(sessionId)
  const hasInitialSessionState = state !== null

  React.useEffect(() => {
    setSourceErrorCode(null)
  }, [sessionId])

  React.useEffect(() => {
    setPendingTakeover(null)
    return () => {
      interactionTakeoverRef.current?.resolve(false)
      interactionTakeoverRef.current = null
    }
  }, [sessionId])

  React.useEffect(() => {
    if (session?.id === sessionId && session.sourceAvailability === "archived") {
      setSourceErrorCode("session_archived")
    }
  }, [session?.id, session?.sourceAvailability, sessionId])

  const handleCommandQueryChange = React.useCallback((query: string | null) => {
    setCommandQuery(query)
  }, [])
  const handleTimelineGroupOpenChange = React.useCallback((key: string, open: boolean) => {
    setTimelineGroupOpenByKey((current) => {
      if (current[key] === open) return current
      return { ...current, [key]: open }
    })
  }, [])
  const handleTimelineItemOpenChange = React.useCallback((itemId: string, open: boolean) => {
    setTimelineItemOpenById((current) => {
      if (current[itemId] === open) return current
      return { ...current, [itemId]: open }
    })
  }, [])

  const handleSelectionChange = async (
    selections: { model?: string; permission?: string; agent?: string },
  ): Promise<boolean> => {
    if (!session || session.id !== sessionId) return false
    if (openCode && (selectionWritesRef.current.has(session.id) || messageInFlightRef.current.has(session.id))) return false
    const selectionPatch = selectionPatchFromComposerSelections(state?.state?.selections ?? {}, selections)
    if (Object.keys(selectionPatch).length === 0) return true

    const previousRuntimeState = state?.state ?? null
    const selectionUpdateSeq = selectionUpdateSeqRef.current + 1
    selectionUpdateSeqRef.current = selectionUpdateSeq
    if (openCode) setSelectionOwner(session.id)
    else setState((current) =>
      current
        ? {
            ...current,
            state: runtimeStateWithSelections(current.state, current.session, selectionPatch),
          }
        : current,
    )
    try {
      const previousWrite = selectionWritesRef.current.get(session.id) ?? Promise.resolve()
      const write = previousWrite.catch(() => undefined).then(() => dashboardApi.updateSessionSelections(token, session.id, selectionPatch))
      selectionWritesRef.current.set(session.id, write)
      const result = await write.finally(() => {
        if (selectionWritesRef.current.get(session.id) === write) selectionWritesRef.current.delete(session.id)
      })
      if (selectionUpdateSeqRef.current !== selectionUpdateSeq) return true
      if (openCode) {
        if (!result.ok || !result.state || !Object.entries(selectionPatch).every(([key, value]) =>
          result.state?.selections[key] === value)) throw new Error(tSession("updateSelectionsFailed"))
        setState((current) => current?.session.id === session.id
          ? { ...current, state: nativeSelectionState(current.state, result.state, session.id, sessionRuntimeId(session)) ?? null }
          : current)
        return true
      }
      setState((current) =>
        current && current.session.id === session.id
          ? {
              ...current,
              state: runtimeStateWithSelectionResult(
                current.state,
                current.session,
                selectionPatch,
                result.state,
              ),
            }
          : current,
      )
      return true
    } catch (err) {
      // An official operation can partially succeed. Read the actual selection before rolling back.
      const actual = openCode || sessionRuntimeType(session) === "dsh"
        ? await dashboardApi.getSessionRuntimeState(token, session.id).catch(() => null)
        : null
      if (selectionUpdateSeqRef.current === selectionUpdateSeq) {
        setState((current) =>
          current && current.session.id === session.id
            ? {
                ...current,
                state: openCode
                  ? nativeSelectionState(current.state, actual?.state, session.id, sessionRuntimeId(session)) ?? null
                  : actual?.state ?? runtimeStateWithSelectionRollback(
                  current.state,
                  current.session,
                  previousRuntimeState?.selections ?? {},
                  selectionPatch,
                ),
              }
            : current,
        )
      }
      if (selectionUpdateSeqRef.current === selectionUpdateSeq) {
        toast.error(err instanceof Error ? err.message : tSession("updateSelectionsFailed"))
      }
      return selectionUpdateSeqRef.current !== selectionUpdateSeq
    } finally {
      if (openCode) {
        setSelectionOwner((id) => id === session.id ? null : id)
        if (activeSessionIdRef.current === session.id) recoverOpenCodeRef.current?.(session.id)
      }
    }
  }

  const applyOptimisticItems = React.useCallback((next: SessionRemoteState): SessionRemoteState => ({
    ...next,
    items: preserveOptimisticItems(next.items, getOptimisticItems(sessionId)),
  }), [getOptimisticItems, sessionId])
  const applyOptimisticItemsRef = React.useRef(applyOptimisticItems)
  const clearResolvedOptimisticMessagesRef = React.useRef(clearResolvedOptimisticMessages)
  const getOptimisticSessionStateRef = React.useRef(getOptimisticSessionState)
  const onSessionUpdatedRef = React.useRef(onSessionUpdated)
  const tSessionRef = React.useRef(tSession)

  React.useEffect(() => {
    applyOptimisticItemsRef.current = applyOptimisticItems
    clearResolvedOptimisticMessagesRef.current = clearResolvedOptimisticMessages
    getOptimisticSessionStateRef.current = getOptimisticSessionState
    onSessionUpdatedRef.current = onSessionUpdated
    tSessionRef.current = tSession
  }, [applyOptimisticItems, clearResolvedOptimisticMessages, getOptimisticSessionState, onSessionUpdated, tSession])

  React.useEffect(() => {
    setTimelineGroupOpenByKey({})
    setTimelineItemOpenById({})
    catalogFetchKeyRef.current = null
  }, [sessionId])

  React.useEffect(() => {
    setCommandsFailed(false)
    const commandMenuOpen = commandQuery !== null
    if (!commandMenuOpen || !commandSessionId) {
      setRuntimeCommands([])
      setCommandsLoading(false)
      return
    }
    let cancelled = false
    setRuntimeCommands([])
    setCommandsLoading(true)
    const timer = window.setTimeout(() => {
      void dashboardApi.getSessionCommands(token, commandSessionId).then((response) => {
        if (cancelled) return
        if (!Array.isArray(response.commands)) throw new Error("Missing command catalog")
        setRuntimeCommands(response.commands)
      }).catch(() => {
        if (cancelled) return
        setRuntimeCommands([])
        setCommandsFailed(true)
      }).finally(() => {
        if (cancelled) return
        setCommandsLoading(false)
      })
    }, COMMAND_QUERY_DEBOUNCE_MS)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [commandQuery !== null, commandSessionId, commandsRevision, token])

  React.useEffect(() => {
    const runtime = sessionRuntime
    if (!runtime) return
    const needsModelCatalog = !openCode && canUseModelCatalog && !state?.catalogs.model
    const needsPermissionCatalog = canUsePermissionCatalog && !state?.catalogs.permission
    if (!needsModelCatalog && !needsPermissionCatalog) return
    const catalogFetchKey = [
      sessionId,
      runtime,
      needsModelCatalog ? "model" : "no-model",
      needsPermissionCatalog ? "permission" : "no-permission",
    ].join(":")
    if (catalogFetchKeyRef.current === catalogFetchKey) return
    catalogFetchKeyRef.current = catalogFetchKey

    let cancelled = false
    void Promise.all([
      needsModelCatalog
        ? dashboardApi.getSessionModelCatalog(token, sessionId)
        : Promise.resolve(null),
      needsPermissionCatalog
        ? dashboardApi.getSessionPermissionCatalog(token, sessionId)
        : Promise.resolve(null),
    ])
      .then(([modelCatalogResponse, permissionCatalogResponse]) => {
        if (cancelled) return
        setState((current) => {
          if (!current || current.session.id !== sessionId) return current
          return {
            ...current,
            catalogs: {
              ...current.catalogs,
              ...(modelCatalogResponse ? { model: modelCatalogResponse.catalog } : {}),
              ...(permissionCatalogResponse
                ? { permission: permissionCatalogResponse.catalog }
                : {}),
            },
          }
        })
      })
      .catch(() => {
        if (catalogFetchKeyRef.current === catalogFetchKey) {
          catalogFetchKeyRef.current = null
        }
        if (cancelled || process.env.NODE_ENV === "production") return
        console.debug("[AgentsAnywhere] session catalog refresh failed", {
          sessionId,
          runtime,
        })
      })

    return () => {
      cancelled = true
    }
  }, [
    canUseModelCatalog,
    canUsePermissionCatalog,
    sessionId,
    sessionRuntime,
    state?.catalogs.model,
    state?.catalogs.permission,
    token,
  ])

  React.useEffect(() => {
    const optimisticState = getOptimisticSessionState(sessionId)
    if (isLocalOptimisticSession) {
      if (optimisticState) {
        setState(remoteStateFromOptimisticState(optimisticState))
      }
      return
    }
    const optimisticItems = getOptimisticItems(sessionId)
    setState((current) => {
      if (!current) return current
      const serverItems = current.items.filter((item) => !isOptimisticTimelineItem(item))
      return { ...current, items: preserveOptimisticItems(serverItems, optimisticItems) }
    })
  }, [getOptimisticItems, getOptimisticSessionState, isLocalOptimisticSession, sessionId])

  React.useEffect(() => {
    setComposerDraftState(readComposerDraftState(sessionId))
    setSending(messageInFlightRef.current.has(sessionId))
  }, [sessionId])

  const setComposerDraft = React.useCallback((value: string) => {
    writeComposerDraft(sessionId, value)
    setComposerDraftState({ sessionId, value })
  }, [sessionId])

  React.useEffect(() => {
    if (!composerInsertion || composerInsertion.sessionId !== sessionId) return
    const currentValue = composerDraftState.sessionId === sessionId ? composerDraftState.value : readComposerDraft(sessionId)
    const separator = currentValue.trim().length > 0 && !/\s$/.test(currentValue) ? " " : ""
    setComposerDraft(`${currentValue}${separator}${composerInsertion.text}`)
    consumeComposerInsertion(composerInsertion.id)
  }, [composerInsertion, composerDraftState, consumeComposerInsertion, sessionId, setComposerDraft])

  React.useEffect(() => {
    if (!state) {
      onMemorySnapshotUpdated?.(null)
      return
    }
    onMemorySnapshotUpdated?.({
      session: state.session,
      state: state.state ?? null,
      items: state.items,
      notices: state.notices,
      nextSeq: state.nextSeq,
      hasMore: state.hasMore,
      timelineResetVersion: state.timelineResetVersion,
      serverTime: state.serverTime,
      pendingInteractionCount: blockingInteractions(state.notices, state.session.id).length,
    })
  }, [onMemorySnapshotUpdated, state])

  React.useEffect(() => {
    onStreamProgress?.(sessionId, state?.nextSeq ?? 0)
  }, [onStreamProgress, sessionId, state?.nextSeq])

  React.useEffect(() => {
    return () => onStreamProgress?.(sessionId, null)
  }, [onStreamProgress, sessionId])

  const distanceFromBottom = React.useCallback(() => {
    const viewport = timelineRef.current
    if (!viewport) return 0
    return viewport.scrollHeight - viewport.scrollTop - viewport.clientHeight
  }, [])

  const updateScrollBottomState = React.useCallback(() => {
    setShowScrollBottom(distanceFromBottom() > 96)
  }, [distanceFromBottom])

  React.useLayoutEffect(() => {
    const viewport = timelineRef.current
    const content = timelineContentRef.current
    if (!viewport || !content) return
    const follow = createTimelineScrollFollow(viewport, content, updateScrollBottomState, () => {
      pruneAfterScrollCleanupRef.current?.()
    })
    timelineFollowRef.current = follow
    return () => {
      follow.dispose()
      timelineFollowRef.current = null
      pruneAfterScrollCleanupRef.current?.()
    }
  }, [session?.id, sessionId, updateScrollBottomState])

  React.useEffect(() => {
    return () => {
      if (initialScrollQuietTimerRef.current !== null) {
        window.clearTimeout(initialScrollQuietTimerRef.current)
      }
      if (initialScrollFallbackTimerRef.current !== null) {
        window.clearTimeout(initialScrollFallbackTimerRef.current)
      }
      if (pruneAfterScrollTimerRef.current !== null) {
        window.clearTimeout(pruneAfterScrollTimerRef.current)
      }
    }
  }, [])

  const loadOlderTimeline = React.useCallback(async () => {
    if (loadingOlderRef.current || loadingOlder || !state?.hasMore) return
    const oldestItem = state.items[0]
    if (!oldestItem) return
    const lifecycle = previewLifecycleRef.current
    if (!lifecycle || lifecycle.sessionId !== sessionId) return
    const previewAttempt = lifecycle?.capture() ?? null
    const isCurrent = () => activeSessionIdRef.current === sessionId &&
      previewLifecycleRef.current === lifecycle

    const viewport = timelineRef.current
    const previousScrollHeight = viewport?.scrollHeight ?? 0
    const previousScrollTop = viewport?.scrollTop ?? 0

    loadingOlderRef.current = true
    setLoadingOlder(true)
    try {
      const older = await dashboardApi.getSessionTimelineBefore(
        token,
        sessionId,
        oldestItem.orderSeq,
        TIMELINE_PAGE_LIMIT,
      )
      if (!isCurrent()) return
      try { setState((current) => {
        if (!current) return current
        if (older.items.length === 0) return { ...current, hasMore: older.hasMore, serverTime: older.serverTime }
        const items = mergeTimelineItems(older.items, current.items)
        pendingPrependScrollRestoreRef.current = {
          scrollHeight: previousScrollHeight,
          scrollTop: previousScrollTop,
        }
        const next = {
          ...current,
          items,
          hasMore: older.hasMore,
          nextSeq: Math.max(current.nextSeq, older.nextSeq),
          serverTime: older.serverTime,
        }
        return lifecycle?.cold(previewAttempt, current, next, older.items) ?? next
      }) } finally { lifecycle?.scheduled() }
    } catch (err) {
      if (isCurrent()) toast.error(err instanceof Error ? err.message : tSession("loadFailed"))
    } finally {
      if (isCurrent()) {
        loadingOlderRef.current = false
        setLoadingOlder(false)
      }
    }
  }, [loadingOlder, sessionId, setState, state?.hasMore, state?.items, tSession, token])

  const handleTimelineScroll = React.useCallback(() => {
    const viewport = timelineRef.current
    updateScrollBottomState()
    if (!viewport || viewport.scrollTop > LOAD_OLDER_SCROLL_THRESHOLD) return
    void loadOlderTimeline()
  }, [loadOlderTimeline, updateScrollBottomState])

  // A first page that does not fill the viewport cannot be scrolled, so the
  // scroll handler above never fires. Pull older pages until it can scroll.
  React.useEffect(() => {
    if (loading || loadingOlder || !state?.hasMore) return
    if (!needsOlderTimelinePage(timelineRef.current, state.hasMore)) return
    void loadOlderTimeline()
  }, [loadOlderTimeline, loading, loadingOlder, state])

  React.useEffect(() => {
    initialScrollDoneRef.current = false
    if (initialScrollQuietTimerRef.current !== null) {
      window.clearTimeout(initialScrollQuietTimerRef.current)
      initialScrollQuietTimerRef.current = null
    }
    if (initialScrollFallbackTimerRef.current !== null) {
      window.clearTimeout(initialScrollFallbackTimerRef.current)
      initialScrollFallbackTimerRef.current = null
    }
    setSending(messageInFlightRef.current.has(sessionId))
    loadingOlderRef.current = false
    setLoadingOlder(false)
    pendingPrependScrollRestoreRef.current = null
    setInterrupting(false)
    setError(null)
    const optimisticState = getOptimisticSessionStateRef.current(sessionId)
    eventSequenceCursor.switchTo(sessionId, optimisticState?.nextSeq ?? 0)
    if (optimisticState) {
      setState(remoteStateFromOptimisticState(optimisticState))
      eventSequenceCursor.advance(sessionId, optimisticState.nextSeq)
      setLoading(false)
    } else {
      setLoading(true)
      setState(null)
    }
  }, [
    isLocalOptimisticSession,
    onSessionUpdated,
    sessionId,
    token,
  ])

  React.useEffect(() => {
    if (isLocalOptimisticSession) return
    let cancelled = false
    let socket: WebSocket | null = null
    let connectionAttempt = 0
    let previewAttempt: PreviewAttempt | null = null
    let expiryTimer: number | null = null
    let expiryGeneration = 0
    let isOpenCode = false
    let foreground = document.visibilityState !== "hidden"
    let foregroundReconnect = !foreground
    const recoveryOwners = new WeakMap<ReceivedSessionEvent, PreviewAttempt | null>()
    let reconnectTimer: number | null = null
    let refetchPromise: Promise<void> | null = null
    let recoveryPromise: Promise<void> | null = null
    let recoveryStarting = false
    let snapshotReady = false
    let socketSubscribed = false
    let bufferedEvents: ReceivedSessionEvent[] = []
    const bufferedEventSizes = new WeakMap<ReceivedSessionEvent, number>()
    let processedEventIds = new Set<string>()
    const withPreview = (next: SessionRemoteState, view: OpenCodePreviewView | null): SessionRemoteState =>
      next.openCodePreview === view ? next : { ...next, openCodePreview: view }
    const advancePreview = (next: SessionRemoteState, observations: OpenCodePreviewObservation[]): SessionRemoteState => {
      isOpenCode = sessionRuntimeType(next.session) === "opencode"
      const owner = previewAttempt?.owner
      if (!foreground && isOpenCode) {
        foregroundReconnect = true
        owner?.close()
      }
      return withPreview(next, owner && !owner.closed()
        ? owner.advance(next.session, observations, performance.now()) : null)
    }
    const cancelExpiry = () => {
      expiryGeneration += 1
      if (expiryTimer !== null) window.clearTimeout(expiryTimer)
      expiryTimer = null
    }
    const scheduleExpiry = () => {
      cancelExpiry()
      if (cancelled) return
      // Runtime identity may arrive only after the app has already resumed.
      // Preserve the earlier background fence until an OpenCode commit can
      // request its fresh socket; never reconnect unrelated runtimes for it.
      if (isOpenCode && foreground && foregroundReconnect) { resume(); return }
      const owner = previewAttempt?.owner
      const expiry = owner?.nextExpiry()
      if (!owner || expiry == null) return
      const generation = expiryGeneration
      expiryTimer = window.setTimeout(() => {
        if (cancelled || previewAttempt?.owner !== owner || generation !== expiryGeneration) return
        expiryTimer = null
        try {
          setState(current => current ? withPreview(current, owner.sweep(performance.now())) : current)
        } finally { scheduleExpiry() }
      }, Math.max(0, expiry - performance.now()))
    }
    const coldPreview = (
      captured: PreviewAttempt | null,
      before: SessionRemoteState | null,
      next: SessionRemoteState,
      items: TimelineItem[],
      options: { older?: boolean; removalWatermark?: number } = {},
    ): SessionRemoteState => {
      const observations = captured && captured === previewAttempt
        ? prepareOpenCodePreviewObservations(before?.items ?? [], next.items, items, options) : []
      return advancePreview(next, observations)
    }
    const lifecycle: PreviewLifecycle = {
      sessionId, capture: () => previewAttempt,
      cold: (captured, before, next, items) => coldPreview(captured, before, next, items, { older: true }),
      scheduled: scheduleExpiry,
    }
    previewLifecycleRef.current = lifecycle
    const renderBuffer = createSessionEventBuffer<ReceivedSessionEvent>((events) => {
      if (cancelled) return
      try { setState((current) => {
        let next = current
        const observations: OpenCodePreviewObservation[] = []
        // Finish every fallible pure merge/observation preparation before
        // advancing the mutable gate. One serial-store commit publishes both.
        for (const event of events) {
          if (next && event.sequence < next.nextSeq) continue
          const previous = next
          next = mergeSessionEvent(next, event)
          if (!previous || !next) continue
          const ownsReceipt = event.receipt.kind === "live"
            ? event.receipt.connection === socket
            : recoveryOwners.get(event) === previewAttempt
          if (!ownsReceipt) continue
          const items = event.type === "timeline.snapshot" && Array.isArray(event.payload.items)
            ? event.payload.items.filter(isTimelineItem)
            : (event.type === "timeline.item_created" || event.type === "timeline.item_updated") && isTimelineItem(event.payload.item)
              ? [event.payload.item] : []
          observations.push(...prepareOpenCodePreviewObservations(previous.items, next.items, items, {
            event: event.type === "timeline.snapshot" ? undefined : event,
            removalWatermark: event.type === "timeline.snapshot" ? event.sequence : undefined,
          }))
        }
        return next ? advancePreview(next, observations) : next
      }) } finally { scheduleExpiry() }
      const items = events.flatMap((event) => {
        const item = readPayloadValue<TimelineItem>(event.payload.item)
        if (item) return [item]
        return Array.isArray(event.payload.items) ? event.payload.items.filter(isTimelineItem) : []
      })
      if (items.length > 0) clearResolvedOptimisticMessagesRef.current(sessionId, items)
    })
    const refetch = (reason: string) => {
      if (refetchPromise) return refetchPromise
      const captured = previewAttempt
      refetchPromise = loadInitialSessionState(token, sessionId, { reason })
        .then(({ canonical: next, rawItems }) => {
          if (cancelled) return
          const merged = applyOptimisticItemsRef.current(next)
          renderBuffer.clear()
          clearResolvedOptimisticMessagesRef.current(sessionId, merged.items)
          eventSequenceCursor.replaceFromSnapshot(
            sessionId,
            cursorSequence(next.eventCursor) || next.nextSeq,
          )
          processedEventIds = new Set()
          try { setState((current) => coldPreview(captured, current, {
            ...merged,
            timelineResetVersion: nextTimelineResetVersion(current?.timelineResetVersion ?? 0, true),
          }, rawItems, { removalWatermark: next.nextSeq })) } finally { scheduleExpiry() }
          onSessionUpdatedRef.current?.(next.session)
        })
        .catch(() => undefined)
        .finally(() => {
          refetchPromise = null
        })
      return refetchPromise
    }

    const applyEvent = (event: ReceivedSessionEvent) => {
      if (cancelled || event.sessionId !== sessionId) return
      if (event.type === "keepalive") return
      const usesDurableEventIdDedup = sessionEventUsesDurableEventIdDedup(event)
      if (!eventSequenceCursor.accepts(sessionId, event.sequence)) return
      if (!acceptSessionEventId(event, processedEventIds)) return
      if (usesDurableEventIdDedup) {
        if (processedEventIds.size > 1000) {
          processedEventIds = new Set(Array.from(processedEventIds).slice(-500))
        }
      }
      if (event.type === "session.refetch_required") {
        void recoverEvents(
          eventSequenceCursor.current(sessionId),
          "session.refetch_required",
        )
        return
      }
      if (!sessionEventCanUpdateState(event)) {
        eventSequenceCursor.advance(sessionId, event.sequence)
        return
      }
      renderBuffer.push(event)
      eventSequenceCursor.advance(sessionId, event.sequence)
    }

    const recoverEvents = async (afterSeq: number, reason: string) => {
      if (recoveryPromise || recoveryStarting) return recoveryPromise
      recoveryStarting = true
      const captured = previewAttempt
      // Events received before this recovery request causally precede its
      // response. Apply them first so the recovered live projection wins at
      // the same sequence; events received during the request remain queued.
      // recoveryStarting also makes a buffered refetch_required join this
      // recovery instead of recursively starting another one.
      drainBufferedEvents({ allowWhileRecoveryStarting: true })
      const recoveryAfterSeq = Math.max(
        afterSeq,
        eventSequenceCursor.current(sessionId),
      )
      try {
        const recoveryRequest = dashboardApi.getSessionEvents(token, sessionId, `seq:${recoveryAfterSeq}`)
          .then(async (recovery) => {
            if (cancelled) return
            if (recovery.snapshotRequired) {
              return refetch(`${reason}:snapshot-required`)
            }
            const recoveredSession = recovery.events.reduce<SessionView | null>(
              (latest, event) => {
                if (event.type !== "session.meta.updated") return latest
                return readPayloadValue<SessionView>(event.payload.session) ?? latest
              },
              null,
            )
            const shouldReadLiveCapabilities = recoveredSession?.connectorStatus === "online"
            for (const event of recovery.events) {
              if (event.type === "runtime.capability.updated" && shouldReadLiveCapabilities) {
                continue
              }
              const received: ReceivedSessionEvent = { ...event, receipt: Object.freeze({ kind: "recovery" }) }
              recoveryOwners.set(received, captured)
              applyEvent(received)
            }
            eventSequenceCursor.advance(
              sessionId,
              cursorSequence(recovery.nextCursor),
            )
            if (shouldReadLiveCapabilities) {
              // Split the queue before starting the live read. On success,
              // only capability projections older than that boundary are
              // superseded; updates arriving during the request stay queued.
              const bufferedBeforeLiveRead = bufferedEvents
              bufferedEvents = []
              try {
                const liveCapabilities = await dashboardApi.getSessionRuntimeCapabilities(
                  token,
                  sessionId,
                )
                if (cancelled) {
                  bufferedEvents = bufferedEventsAfterLiveCapabilityRead(
                    bufferedBeforeLiveRead,
                    bufferedEvents,
                    false,
                  )
                  return
                }
                bufferedEvents = bufferedEventsAfterLiveCapabilityRead(
                  bufferedBeforeLiveRead,
                  bufferedEvents,
                  true,
                )
                renderBuffer.flush()
                setState((current) => {
                  if (!current) return current
                  const nextCapabilities = mergeEffectiveCapabilities(
                    current.effectiveCapabilities,
                    liveCapabilities.capabilitySet,
                  )
                  return nextCapabilities === current.effectiveCapabilities
                    ? current
                    : {
                        ...current,
                        effectiveCapabilities: nextCapabilities,
                        serverTime: liveCapabilities.serverTime,
                      }
                })
              } catch {
                bufferedEvents = bufferedEventsAfterLiveCapabilityRead(
                  bufferedBeforeLiveRead,
                  bufferedEvents,
                  false,
                )
                // Keep the last live/snapshot value instead of replacing it
                // with a potentially older persisted recovery projection.
              }
            }
          })
          .catch(() => refetch(`${reason}:recovery-failed`))
        recoveryPromise = settleSessionEventRecovery(
          recoveryRequest,
          () => {
            recoveryPromise = null
            recoveryStarting = false
          },
          drainBufferedEvents,
        )
        return recoveryPromise
      } catch {
        return undefined
      } finally {
        // Synchronous setup failures happen before settleSessionEventRecovery
        // owns cleanup.
        if (!recoveryPromise) {
          recoveryStarting = false
          drainBufferedEvents()
        }
      }
    }

    function drainBufferedEvents(
      options: { allowWhileRecoveryStarting?: boolean } = {},
    ) {
      const pending = bufferedEvents
      bufferedEvents = []
      const remaining = drainSessionEventBuffer(
        pending,
        applyEvent,
        () => Boolean(
          recoveryPromise || (
            recoveryStarting && !options.allowWhileRecoveryStarting
          ),
        ),
      )
      if (remaining.length > 0) {
        bufferedEvents = [...remaining, ...bufferedEvents]
      }
    }

    const recoverAfterSubscription = async (connection: WebSocket, reason: string) => {
      const pendingRecovery = recoveryPromise
      if (pendingRecovery) await pendingRecovery
      if (cancelled || socket !== connection || !snapshotReady || !socketSubscribed) return
      await recoverEvents(eventSequenceCursor.current(sessionId), reason)
    }

    const connect = async () => {
      const attempt = ++connectionAttempt
      const ownerAttempt: PreviewAttempt = { owner: null }
      previewAttempt = ownerAttempt
      try {
        const ticket = await dashboardApi.createWsTicket(token, createClientId("web"), sessionId)
        if (cancelled || attempt !== connectionAttempt) return
        socketSubscribed = false
        const connection = new WebSocket(dashboardApi.sessionWebSocketUrl(sessionId, ticket.ticket))
        socket = connection
        ownerAttempt.owner = new OpenCodePreviewOwner(sessionId, connection)
        let overflowed = false
        if (!foreground) ownerAttempt.owner.close()
        connection.onopen = () => {
          if (cancelled || socket !== connection) return
          streamConnectedRef.current = true
        }
        connection.onmessage = (message) => {
          if (cancelled || overflowed || socket !== connection || typeof message.data !== "string") return
          const receivedAt = performance.now()
          if (message.data.length > 1024 * 1024) {
            overflowed = true // Fence receipt immediately, before the close handshake.
            ownerAttempt.owner?.close()
            cancelExpiry()
            bufferedEvents = []
            connection.close(1009, "Session event exceeds buffer limit")
            setState(current => current ? withPreview(current, null) : current)
            return
          }
          const event = parseProtocolEvent(message.data)
          if (!event || event.sessionId !== sessionId) return
          if (event.type === "session.subscribed") {
            // The Server registers the broker subscription before emitting this
            // event. Recover only after that point so a same-sequence live
            // projection cannot fall between recovery and socket registration.
            if (socketSubscribed) return
            socketSubscribed = true
            ownerAttempt.owner?.subscribe(event.sequence, receivedAt)
            if (snapshotReady) {
              void recoverAfterSubscription(connection, "websocket.subscribed")
            }
            return
          }
          const received: ReceivedSessionEvent = {
            ...event, receipt: Object.freeze({ kind: "live", connection, receivedAt }),
          }
          if (!snapshotReady || recoveryPromise || recoveryStarting) {
            const size = message.data.length * 2
            if (!sessionEventBufferHasRoom(bufferedEvents.map(value => bufferedEventSizes.get(value) ?? (2 * 1024 * 1024)), size)) {
              overflowed = true
              ownerAttempt.owner?.close()
              cancelExpiry()
              bufferedEvents = []
              connection.close(1009, "Session recovery buffer limit")
              setState(current => current ? withPreview(current, null) : current)
              return
            }
            bufferedEventSizes.set(received, size)
            bufferedEvents.push(received)
            return
          }
          applyEvent(received)
        }
        connection.onclose = () => {
          if (cancelled || socket !== connection) return
          socket = null // Invalidate immediately, including the reconnect gap.
          ownerAttempt.owner?.close()
          cancelExpiry()
          socketSubscribed = false
          streamConnectedRef.current = false
          reconnectTimer = window.setTimeout(() => {
            if (cancelled || attempt !== connectionAttempt) return
            reconnectTimer = null
            void connect()
          }, 1200)
          setState(current => current ? withPreview(current, null) : current)
        }
      } catch {
        if (cancelled || attempt !== connectionAttempt) return
        reconnectTimer = window.setTimeout(() => {
          if (cancelled || attempt !== connectionAttempt) return
          reconnectTimer = null
          void connect()
        }, 2000)
      }
    }

    const closeForBackground = () => {
      if (cancelled) return
      foreground = false
      foregroundReconnect = true
      if (!isOpenCode) return
      previewAttempt?.owner?.close()
      cancelExpiry()
      setState(current => current ? withPreview(current, null) : current)
    }
    const resume = () => {
      if (cancelled || document.visibilityState === "hidden") return
      foreground = true
      if (!isOpenCode || !foregroundReconnect) return
      foregroundReconnect = false
      connectionAttempt += 1
      previewAttempt?.owner?.close()
      cancelExpiry()
      if (reconnectTimer !== null) window.clearTimeout(reconnectTimer)
      reconnectTimer = null
      const previous = socket
      socket = null
      socketSubscribed = false
      streamConnectedRef.current = false
      previous?.close()
      void connect()
    }
    const visibilityChanged = () => {
      if (document.visibilityState === "hidden") closeForBackground()
      else resume()
    }
    const recoverInteraction = (id: string) => {
      if (id === sessionId && !cancelled) void recoverEvents(eventSequenceCursor.current(id), "opencode.interaction")
    }
    recoverOpenCodeRef.current = recoverInteraction
    document.addEventListener("visibilitychange", visibilityChanged)
    window.addEventListener("blur", closeForBackground)
    window.addEventListener("focus", resume)

    void connect()
    const initialPreviewAttempt = previewAttempt

    loadInitialSessionState(token, sessionId, {
      reason: "session-detail.initial-load",
    })
      .then(({ canonical: next, rawItems }) => {
        if (cancelled) return
        setError(null)
        const merged = applyOptimisticItemsRef.current(next)
        clearResolvedOptimisticMessagesRef.current(sessionId, merged.items)
        try { setState((current) => coldPreview(initialPreviewAttempt, current,
          current ? mergeSessionSnapshot(current, merged) : merged, rawItems,
          { removalWatermark: next.nextSeq })) } finally { scheduleExpiry() }
        eventSequenceCursor.advance(
          sessionId,
          cursorSequence(next.eventCursor) || next.nextSeq,
        )
        onSessionUpdatedRef.current?.(next.session)
        snapshotReady = true
        if (socketSubscribed && socket) {
          void recoverAfterSubscription(socket, "websocket.initial-subscription")
        } else {
          drainBufferedEvents()
        }
      })
      .catch((err) => {
        if (!cancelled) {
          snapshotReady = true
          setError(err instanceof Error ? err.message : tSessionRef.current("loadFailed"))
          setLoading(false)
          if (socketSubscribed && socket) {
            void recoverAfterSubscription(socket, "websocket.initial-subscription")
          } else {
            drainBufferedEvents()
          }
        }
      })

    return () => {
      cancelled = true
      connectionAttempt += 1
      if (recoverOpenCodeRef.current === recoverInteraction) recoverOpenCodeRef.current = null
      document.removeEventListener("visibilitychange", visibilityChanged)
      window.removeEventListener("blur", closeForBackground)
      window.removeEventListener("focus", resume)
      previewAttempt?.owner?.close()
      cancelExpiry()
      if (previewLifecycleRef.current === lifecycle) previewLifecycleRef.current = null
      renderBuffer.dispose()
      bufferedEvents = []
      streamConnectedRef.current = false
      if (reconnectTimer !== null) window.clearTimeout(reconnectTimer)
      socket?.close()
    }
  }, [
    isLocalOptimisticSession,
    sessionId,
    token,
  ])

  const handleSend = async (
    content: string,
    attachments: AttachedFile[],
    selections: { model?: string; permission?: string; agent?: string },
    action: SessionMessageAction,
  ): Promise<boolean> => {
    if (!session || session.id !== sessionId || (!content.trim() && attachments.length === 0) ||
      messageInFlightRef.current.has(session.id) || interrupting || !session.takeover ||
      session.archived || session.connectorStatus !== "online" ||
      blockingInteractions(state?.notices ?? [], session.id).length > 0) return false
    const nativeOpenCode = sessionRuntimeType(session) === "opencode"
    if (nativeOpenCode && (selectionOwner === session.id || selectionWritesRef.current.has(session.id))) return false
    const retry = composerDraftState.sessionId === session.id && composerDraftState.value === content
      ? composerDraftState.submission : undefined
    const allowedAction = sessionMessageAction({
      status: runtimeStatus,
      canSendMessage: capabilityIsUsable(effectiveCapabilities, CAPABILITY.sendMessage, sessionRuntimeScope),
      canSteer: capabilityIsUsable(effectiveCapabilities, CAPABILITY.steer, sessionRuntimeScope),
      retryAction: retry?.action,
    })
    if (allowedAction !== action) {
      toast.error(tSession("messageActionUnavailable"))
      return false
    }
    const uploadedAttachments = attachments.flatMap((attachment) =>
      attachment.uploaded ? [attachment.uploaded] : [],
    )
    if (uploadedAttachments.length !== attachments.length) return false
    const fileIds = uploadedAttachments.map((attachment) => attachment.fileId)
    if (retry && JSON.stringify(retry.fileIds) !== JSON.stringify(fileIds)) {
      toast.error(tSession("messageActionUnavailable"))
      return false
    }
    const clientMessageId = retry?.clientMessageId ?? createClientId("msg")
    const selectionPatch = action === "steer" ? {} : selectionPatchFromComposerSelections(runtimeState?.selections ?? {}, selections)
    const inline = nativeOpenCode && action === "send" ? (retry ? retry.selections : selectionPatch) : undefined
    const submission = {
      action, clientMessageId, fileIds,
      ...(inline && Object.keys(inline).length ? { selections: inline } : {}),
    }
    // Persist intent before dispatch so a failed steer cannot become a new turn after remount.
    writeComposerDraft(session.id, content, submission)
    setComposerDraftState((current) => current.sessionId === session.id && current.value === content
      ? { ...current, submission } : current)
    messageInFlightRef.current.add(session.id)
    const messageText = nativeOpenCode ? content.trim() : content.trim() || tNew("attachmentOnlyPrompt")
    timelineFollowRef.current?.resume()
    const optimisticMessage = buildOptimisticUserMessage({
      sessionId: session.id,
      clientMessageId,
      text: messageText,
      attachments,
      items: state?.items ?? [],
      nextSeq: state?.nextSeq ?? eventSequenceCursor.current(sessionId),
    })
    addOptimisticMessage({
      clientMessageId,
      sessionId: session.id,
      item: optimisticMessage,
    })
    const previousRuntimeState = state?.state ?? null
    setState((current) => {
      if (!current || current.session.id !== session.id) return current
      return {
        ...current,
        state: action === "steer" ? current.state : nextOptimisticRuntimeState(current.state, current.session, "waiting"),
        items: mergeTimelineItems(current.items, [optimisticMessage]),
      }
    })
    setSending(true)
    try {
      if (!nativeOpenCode && Object.keys(selectionPatch).length > 0) {
        const selectionResult = await dashboardApi.updateSessionSelections(token, session.id, selectionPatch)
        setState((current) =>
          current
            && current.session.id === session.id ? {
                ...current,
                state: runtimeStateWithSelectionResult(
                  current.state,
                  current.session,
                  selectionPatch,
                  selectionResult.state,
                ),
              }
            : current,
        )
      }
      const options = {
        attachments: uploadedAttachments.map((attachment) => ({ fileId: attachment.fileId })),
        clientMessageId,
        ...(submission.selections ? { selections: submission.selections } : {}),
      }
      if (action === "steer") {
        await dashboardApi.steerSessionMessage(token, session.id, messageText, options)
      } else {
        await dashboardApi.sendSessionMessage(token, session.id, messageText, options)
      }
      if (readComposerDraftState(session.id).submission?.clientMessageId === clientMessageId) {
        writeComposerDraft(session.id, "")
      }
      setComposerDraftState((current) => current.sessionId === session.id &&
        current.submission?.clientMessageId === clientMessageId
        ? { sessionId: session.id, value: "" } : current)
      return true
    } catch (err) {
      const nextSourceErrorCode = sessionSourceErrorCode(err)
      const message = nextSourceErrorCode
        ? sourceErrorMessage(nextSourceErrorCode, tSession, runtimeLabel(sessionRuntimeType(session)))
        : err instanceof Error
          ? err.message
          : tSession("sendFailed")
      markOptimisticMessageFailed(clientMessageId, message)
      setState((current) => {
        if (!current || current.session.id !== session.id) return current
        return {
          ...current,
          state:
            action === "send" && current.state?.status === "waiting"
              ? previousRuntimeState
              : current.state,
          items: current.items.map((item) =>
            timelineClientMessageId(item) === clientMessageId && isOptimisticTimelineItem(item)
              ? markOptimisticItemFailed(item, message)
              : item,
          ),
        }
      })
      if (nextSourceErrorCode) {
        const sourceAvailability = sourceAvailabilityFromError(nextSourceErrorCode)
        const nextSession: SessionView = {
          ...session,
          sourceAvailability,
          sourceAvailabilityReason: message,
          sourceAvailabilityUpdatedAt: new Date().toISOString(),
          sourceObservationOrigin: "operation",
        }
        setState((current) => current?.session.id === session.id ? { ...current, session: nextSession } : current)
        onSessionUpdated?.(nextSession)
        if (activeSessionIdRef.current === session.id) setSourceErrorCode(nextSourceErrorCode)
      } else {
        toast.error(err instanceof Error ? err.message : tSession("sendFailed"))
      }
      return false
    } finally {
      messageInFlightRef.current.delete(session.id)
      if (activeSessionIdRef.current === session.id) setSending(false)
    }
  }

  const handleDismissTakeover = () => {
    setPendingTakeover(null)
    interactionTakeoverRef.current?.resolve(false)
    interactionTakeoverRef.current = null
  }

  const handleConfirmTakeover = async () => {
    if (!session || takeoverBusy) return
    const interactionTakeover = interactionTakeoverRef.current
    const nextTakeover = pendingTakeover ?? !session.takeover
    setTakeoverBusy(true)
    try {
      const result = nextTakeover
        ? await dashboardApi.enableTakeover(token, session.id)
        : await dashboardApi.disableTakeover(token, session.id)
      setState((current) => current?.session.id === session.id ? { ...current, session: result.session } : current)
      onSessionUpdated?.(result.session)
      if (activeSessionIdRef.current !== session.id) return
      setPendingTakeover(null)
      if (interactionTakeover?.sessionId === session.id
        && interactionTakeoverRef.current === interactionTakeover) {
        interactionTakeoverRef.current = null
        interactionTakeover.resolve(result.session.takeover)
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : tSession("updateTakeoverFailed"))
    } finally {
      setTakeoverBusy(false)
    }
  }

  const handleInterrupt = async () => {
    if (!session || interrupting || messageInFlightRef.current.has(session.id)) return
    setInterrupting(true)
    try {
      await dashboardApi.interruptSession(token, session.id)
    } catch (err) {
      toast.error(err instanceof Error ? err.message : tSession("interruptFailed"))
    } finally {
      setInterrupting(false)
    }
  }

  const handleSessionCommand = async (
    command: string,
    options: { args: string[]; raw: string },
  ) => {
    if (!session || session.id !== sessionId) return false
    const { value } = composerDraftState
    let clientCommandId: string | undefined
    if (openCode) {
      if (session.archived || composerDraftState.sessionId !== session.id || value.trim() !== options.raw ||
        messageInFlightRef.current.has(session.id) || selectionWritesRef.current.has(session.id) ||
        !capabilityIsUsable(effectiveCapabilities, CAPABILITY.commands, sessionRuntimeScope)) return false
      const runtimeId = sessionRuntimeId(session)
      const saved = readComposerDraftState(session.id)
      const retry = composerDraftState.command ?? (saved.value === value ? saved.command : undefined)
      clientCommandId = retry?.runtimeId === runtimeId ? retry.clientCommandId : createClientId("cmd")
      const intent = { runtimeId, clientCommandId }
      // Keep the ID through timeouts, remounts and switches. Editing starts a new intent.
      writeComposerDraft(session.id, value, undefined, intent)
      setComposerDraftState((current) => current.sessionId === session.id && current.value === value
        ? { sessionId: session.id, value, command: intent } : current)
      messageInFlightRef.current.add(session.id)
      setSending(true)
    }
    try {
      const response = await dashboardApi.sendSessionCommand(
        token,
        session.id,
        command,
        openCode ? { ...options, clientCommandId } : options,
      )
      if (openCode && clientCommandId) {
        const result = response.result
        const status = result && typeof result === "object" && !Array.isArray(result) && "deliveryStatus" in result
          ? result.deliveryStatus : null
        const accepted = response.command === command && response.ok === true && status === "accepted"
        const rejected = response.command === command && response.ok === false &&
          response.code === "opencode_command_rejected" && status === "rejected"
        if (accepted || rejected) {
          const next = accepted ? "" : value
          const saved = readComposerDraftState(session.id)
          if (saved.command?.clientCommandId === clientCommandId) writeComposerDraft(session.id, next)
          setComposerDraftState((current) => current.sessionId === session.id &&
            current.command?.clientCommandId === clientCommandId
            ? { sessionId: session.id, value: next } : current)
          // A different tab may have already replaced this draft.
          if (accepted && saved.value && saved.command?.clientCommandId !== clientCommandId) return false
        }
        if (!accepted) {
          if (activeSessionIdRef.current === session.id) toast.error(response.message || tSession("commandFailed"))
          return false
        }
      }
      if (activeSessionIdRef.current !== session.id) return false
      if (response.session?.id === session.id) {
        setState((current) => current?.session.id === session.id ? { ...current, session: response.session! } : current)
        onSessionUpdated?.(response.session)
      }
      if (response.message) {
        toast.message(response.message)
      }
      return true
    } catch (err) {
      toast.error(err instanceof Error ? err.message : tSession("commandFailed"))
      return false
    } finally {
      if (openCode) {
        messageInFlightRef.current.delete(session.id)
        if (activeSessionIdRef.current === session.id) {
          setSending(false)
          recoverOpenCodeRef.current?.(session.id)
          live.retry()
        }
      }
    }
  }

  const removeNoticeFromState = React.useCallback((noticeId: string) => {
    setState((current) => {
      if (!current || !current.notices.some((notice) => notice.noticeId === noticeId)) {
        return current
      }
      return {
        ...current,
        notices: current.notices.filter((notice) => notice.noticeId !== noticeId),
      }
    })
  }, [setState])

  const retryOpenCodeCapabilities = live.retry
  const handleRespondInteraction = React.useCallback(async (
    noticeId: string,
    actionId: string,
    input?: Record<string, unknown>,
  ) => {
    if (!session || resolvingNoticeId || interactionTakeoverRef.current || approvalBlocked) return
    setResolvingNoticeId(noticeId)
    setResolvingActionId(actionId)
    try {
      if (!session.takeover) {
        const confirmed = await new Promise<boolean>((resolve) => {
          interactionTakeoverRef.current = { sessionId: session.id, resolve }
          setPendingTakeover(true)
        })
        if (!confirmed) return
      }
      if (openCode) {
        const { capabilitySet } = await dashboardApi.getSessionRuntimeCapabilities(token, session.id)
        if (activeSessionIdRef.current !== session.id) return
        if (!confirmedOpenCodeActions(capabilitySet, session.id, sessionRuntimeId(session), "waiting_approval")) {
          toast.error(tSession("resolveInteractionFailed"))
          return
        }
      }
      const response = await dashboardApi.respondInteraction(token, session.id, noticeId, actionId, input)
      if (response.ok) {
        removeNoticeFromState(noticeId)
        return
      }
      if (rpcErrorRemovesNotice(response.error?.code)) {
        removeNoticeFromState(noticeId)
      }
      toast.error(response.error?.message || tSession("resolveInteractionFailed"))
    } catch (err) {
      toast.error(err instanceof Error ? err.message : tSession("resolveInteractionFailed"))
    } finally {
      if (openCode && activeSessionIdRef.current === session.id) {
        recoverOpenCodeRef.current?.(session.id)
        retryOpenCodeCapabilities()
      }
      setResolvingNoticeId(null)
      setResolvingActionId(null)
    }
  }, [session, resolvingNoticeId, approvalBlocked, openCode, token, tSession, removeNoticeFromState, retryOpenCodeCapabilities])

  React.useLayoutEffect(() => {
    const pendingPrependScrollRestore = pendingPrependScrollRestoreRef.current
    if (pendingPrependScrollRestore) {
      pendingPrependScrollRestoreRef.current = null
      const viewport = timelineRef.current
      if (viewport) {
        viewport.scrollTop =
          viewport.scrollHeight - pendingPrependScrollRestore.scrollHeight + pendingPrependScrollRestore.scrollTop
      }
      updateScrollBottomState()
      return
    }
    timelineFollowRef.current?.schedule()
    updateScrollBottomState()
  }, [runtimeStatus, state?.items.length, state?.notices.length, updateScrollBottomState])

  React.useLayoutEffect(() => {
    if (initialScrollDoneRef.current || !hasInitialSessionState) return

    let cancelled = false
    let resizeObserver: ResizeObserver | null = null

    const clearInitialScrollTimers = () => {
      if (initialScrollQuietTimerRef.current !== null) {
        window.clearTimeout(initialScrollQuietTimerRef.current)
        initialScrollQuietTimerRef.current = null
      }
      if (initialScrollFallbackTimerRef.current !== null) {
        window.clearTimeout(initialScrollFallbackTimerRef.current)
        initialScrollFallbackTimerRef.current = null
      }
    }

    // Finish the first-screen loading phase without overriding a user's scroll.
    const completeInitialLayout = () => {
      if (cancelled || initialScrollDoneRef.current) return
      const viewport = timelineRef.current
      if (!viewport) return

      initialScrollDoneRef.current = true
      clearInitialScrollTimers()
      resizeObserver?.disconnect()
      resizeObserver = null
      setLoading(false)
      timelineFollowRef.current?.scrollNow()
      updateScrollBottomState()
    }

    const scheduleCompleteAfterQuietLayout = () => {
      if (cancelled || initialScrollDoneRef.current) return
      if (initialScrollQuietTimerRef.current !== null) {
        window.clearTimeout(initialScrollQuietTimerRef.current)
      }
      initialScrollQuietTimerRef.current = window.setTimeout(() => {
        initialScrollQuietTimerRef.current = null
        completeInitialLayout()
      }, INITIAL_SCROLL_LAYOUT_QUIET_MS)
    }

    const viewport = timelineRef.current
    const content = timelineContentRef.current
    if (viewport) {
      timelineFollowRef.current?.scrollNow()
      updateScrollBottomState()
    }
    if (content) {
      resizeObserver = new ResizeObserver(() => {
        timelineFollowRef.current?.schedule()
        scheduleCompleteAfterQuietLayout()
      })
      resizeObserver.observe(content)
    }
    scheduleCompleteAfterQuietLayout()
    initialScrollFallbackTimerRef.current = window.setTimeout(
      completeInitialLayout,
      INITIAL_SCROLL_LAYOUT_FALLBACK_MS,
    )

    return () => {
      cancelled = true
      resizeObserver?.disconnect()
      clearInitialScrollTimers()
    }
  }, [hasInitialSessionState, sessionId, updateScrollBottomState])

  const scrollToBottom = React.useCallback(() => {
    pruneAfterScrollCleanupRef.current?.()
    const viewport = timelineRef.current
    const shouldPrune = (state?.items.length ?? 0) > INITIAL_TIMELINE_LIMIT
    if (!viewport) {
      if (shouldPrune) {
        setState((current) =>
          current && current.items.length > INITIAL_TIMELINE_LIMIT
            ? { ...current, items: current.items.slice(-INITIAL_TIMELINE_LIMIT) }
            : current,
        )
      }
      return
    }

    if (pruneAfterScrollTimerRef.current !== null) {
      window.clearTimeout(pruneAfterScrollTimerRef.current)
      pruneAfterScrollTimerRef.current = null
    }

    let settled = false
    const pruneIfAtBottom = () => {
      if (!timelineFollowRef.current?.isFollowing() || distanceFromBottom() > SCROLL_TO_BOTTOM_PRUNE_DISTANCE) return false
      setState((current) =>
        current && current.items.length > INITIAL_TIMELINE_LIMIT
          ? { ...current, items: current.items.slice(-INITIAL_TIMELINE_LIMIT) }
          : current,
      )
      return true
    }
    const cleanup = () => {
      viewport.removeEventListener("scrollend", handleScrollEnd)
      if (pruneAfterScrollTimerRef.current !== null) {
        window.clearTimeout(pruneAfterScrollTimerRef.current)
        pruneAfterScrollTimerRef.current = null
      }
      pruneAfterScrollCleanupRef.current = null
    }
    const finish = () => {
      if (settled) return
      if (shouldPrune && !pruneIfAtBottom()) return
      settled = true
      cleanup()
      if (!shouldPrune) updateScrollBottomState()
    }
    const handleScrollEnd = () => {
      if (settled) return
      settled = true
      cleanup()
      if (shouldPrune && !pruneIfAtBottom()) {
        updateScrollBottomState()
      }
    }
    const scheduleCheck = () => {
      if (settled) return
      pruneAfterScrollTimerRef.current = window.setTimeout(() => {
        pruneAfterScrollTimerRef.current = null
        finish()
        if (!settled) scheduleCheck()
      }, SCROLL_TO_BOTTOM_PRUNE_CHECK_MS)
    }

    if (shouldPrune) {
      pruneAfterScrollCleanupRef.current = () => {
        settled = true
        cleanup()
      }
      viewport.addEventListener("scrollend", handleScrollEnd, { once: true })
      scheduleCheck()
    }
    timelineFollowRef.current?.resume("smooth")
  }, [distanceFromBottom, setState, state?.items.length, updateScrollBottomState])

  const interactions = React.useMemo(
    () => openInteractions(state?.notices ?? [], session?.id ?? sessionId),
    [session?.id, sessionId, state?.notices],
  )
  const blockingInteractionList = React.useMemo(
    () => blockingInteractions(state?.notices ?? [], session?.id ?? sessionId),
    [session?.id, sessionId, state?.notices],
  )
  const timelineInteractions = React.useMemo(
    () => interactions.filter((notice) => !isSessionBlockingInteraction(notice, session?.id ?? sessionId)),
    [interactions, session?.id, sessionId],
  )
  const interactionByTarget = React.useMemo(
    () => new Map(timelineInteractions.map((notice) => [noticeTimelineTargetId(notice), notice])),
    [timelineInteractions],
  )
  const detachedInteractions = timelineInteractions.filter((notice) => !noticeTimelineTargetId(notice))
  const detachedNotifications = React.useMemo(
    () => openNotifications(state?.notices ?? []),
    [state?.notices],
  )
  const blockingInteractionCount = blockingInteractionList.length
  const isCodex = sessionRuntimeScope?.runtimeType === "codex" && session?.id === sessionId
  const codexQuestions = React.useMemo(
    () => openCodexQuestions(isCodex ? state?.items ?? [] : [], sessionId),
    [isCodex, sessionId, state?.items],
  )
  const lastEdit = useLastMessageEdit({
    sessionId, items: state?.items, scope: sessionRuntimeScope,
    capabilities: effectiveCapabilities, status: runtimeStatus,
    enabled: Boolean(session?.id === sessionId && session.takeover && session.connectorStatus === "online" &&
      !isLocalOptimisticSession && !session.archived && !takeoverBusy && !sending && !interrupting &&
      selectionOwner !== sessionId && !blockingInteractionCount && !Number(runtimeState?.metadata.inboxCount)),
    async execute(request) {
      if (activeSessionIdRef.current !== sessionId || messageInFlightRef.current.has(sessionId) ||
        selectionWritesRef.current.has(sessionId)) return false
      messageInFlightRef.current.add(sessionId)
      setSending(true)
      try {
        await dashboardApi.editLastMessage(token, sessionId, request)
        if (activeSessionIdRef.current !== sessionId) return false
        if (request.action === "resend") timelineFollowRef.current?.resume()
        return true
      } finally {
        messageInFlightRef.current.delete(sessionId)
        if (activeSessionIdRef.current === sessionId) {
          setSending(false)
          recoverOpenCodeRef.current?.(sessionId)
          if (openCode) live.retry()
        }
      }
    },
  })
  const replyAction = !lastEdit.editor && isCodex && session?.takeover && session.connectorStatus === "online" &&
    !session.archived && !interrupting && !blockingInteractionCount && !takeoverBusy
    ? sessionMessageAction({
        status: runtimeStatus,
        canSendMessage: capabilityIsUsable(effectiveCapabilities, CAPABILITY.sendMessage, sessionRuntimeScope),
        canSteer: capabilityIsUsable(effectiveCapabilities, CAPABILITY.steer, sessionRuntimeScope),
      }) : null
  // A native question has its own intent. Never upload, overwrite or clear the composer's draft.
  const codexReplies: React.ContextType<typeof CodexReplyContext> = !codexQuestions.size ? null : {
    action: replyAction,
    sending,
    async submit({ action, clientMessageId, content }) {
      if (activeSessionIdRef.current !== sessionId || action !== replyAction ||
          messageInFlightRef.current.has(sessionId)) return false
      messageInFlightRef.current.add(sessionId)
      setSending(true)
      try {
        const reply = action === "steer"
          ? await dashboardApi.steerSessionMessage(token, sessionId, content, { clientMessageId })
          : await dashboardApi.sendSessionMessage(token, sessionId, content, { clientMessageId })
        if (!replyAccepted(reply)) throw new Error()
        return true
      } catch {
        if (activeSessionIdRef.current === sessionId) toast.error(tSession("sendFailed"))
        return false
      } finally {
        messageInFlightRef.current.delete(sessionId)
        if (activeSessionIdRef.current === sessionId) setSending(false)
      }
    },
  }
  const timelineBottomPadding = `calc(${composerHeight}px + ${blockingInteractionStackHeight}px + 2rem)`
  const scrollBottomButtonOffset = `calc(${composerHeight}px + ${blockingInteractionStackHeight}px + 0.5rem)`
  const interactionTargetIds = React.useMemo(
    () => new Set(timelineInteractions.map(noticeTimelineTargetId).filter((id): id is string => Boolean(id))),
    [timelineInteractions],
  )

  React.useEffect(() => {
    if (blockingInteractionCount === 0 && blockingInteractionStackHeight !== 0) {
      setBlockingInteractionStackHeight(0)
    }
  }, [blockingInteractionCount, blockingInteractionStackHeight])

  React.useLayoutEffect(() => {
    const node = composerContainerRef.current
    if (!node) return
    const publishHeight = () => setComposerHeight(Math.ceil(node.getBoundingClientRect().height))
    publishHeight()
    const resizeObserver = new ResizeObserver(publishHeight)
    resizeObserver.observe(node)
    return () => resizeObserver.disconnect()
  }, [session?.id])
  const timelineGroups = React.useMemo(
    () => groupTimelineItems((state?.items ?? []).filter(isVisibleTimelineItem), interactionTargetIds),
    [interactionTargetIds, state?.items],
  )
  const turnReviewDisplay = React.useMemo(() => {
    return buildTurnReviewDisplay(state?.session.id === sessionId ? state.items.filter(isVisibleTimelineItem) : [], {
      root: state?.session.cwd,
      caseInsensitivePaths: connectorDeviceOs === "windows",
      turnInProgress,
    })
  }, [connectorDeviceOs, sessionId, state?.items, state?.session.id, state?.session.cwd, turnInProgress])
  const completedTurnReviewsByEndItemId = React.useMemo(
    () => new Map(turnReviewDisplay.completedTurns.map((turn) => [turn.endItemId, turn])),
    [turnReviewDisplay.completedTurns],
  )
  const turnActionsByGroupKey = React.useMemo(
    () => buildTurnActionsByGroupKey(
      timelineGroups,
      turnInProgress,
    ),
    [timelineGroups, turnInProgress],
  )

  // Updating the draft must not re-render the whole history. Keep the live
  // preview, receipt, review and notice inputs attached to the selected session.
  const timelineEntries = React.useMemo(() => {
    if (!session) return null
    return (
      <OpenCodePreviewProvider value={state?.openCodePreview ?? null}>
        {timelineGroups.map((group) => {
          const groupKey = timelineGroupKey(group)
          const turnAction = turnActionsByGroupKey.get(groupKey)
          const completedTurnReview = timelineGroupItems(group)
            .map((item) => completedTurnReviewsByEndItemId.get(item.id))
            .find((turn) => turn !== undefined)
          const form = group.kind === "single" ? codexQuestions.get(group.item.id) : undefined
          const entry = (
            <TimelineGroupEntry
              group={group}
              token={token}
              session={session}
              interactionByTarget={interactionByTarget}
              resolvingNoticeId={noticeActionOwner}
              resolvingActionId={resolvingActionId}
              groupOpen={group.kind === "single" ? false : timelineGroupOpenByKey[group.key] ?? false}
              itemOpenById={timelineItemOpenById}
              onGroupOpenChange={group.kind === "single"
                ? undefined
                : (open) => handleTimelineGroupOpenChange(group.key, open)}
              onItemOpenChange={handleTimelineItemOpenChange}
              onRespondInteraction={handleRespondInteraction}
            />
          )
          return (
            <React.Fragment key={groupKey}>
              {form ? (
                <CodexQuestionCard draftKey={JSON.stringify([session.id, groupKey])} form={form} store={codexDrafts}>
                  {entry}
                </CodexQuestionCard>
              ) : entry}
              {completedTurnReview && onOpenReview ? (
                <SessionReviewCard
                  key={completedTurnReview.review.key}
                  review={completedTurnReview.review}
                  onReview={() => onOpenReview({
                    orderSeq: completedTurnReview.endOrderSeq,
                    resetVersion: state?.timelineResetVersion ?? 0,
                  })}
                />
              ) : null}
              {turnAction ? (
                <TurnActions
                  token={token}
                  sessionId={session.id}
                  action={turnAction}
                />
              ) : null}
            </React.Fragment>
          )
        })}
      </OpenCodePreviewProvider>
    )
  }, [
    session, token, state?.openCodePreview, state?.timelineResetVersion,
    timelineGroups, codexQuestions, codexDrafts, turnActionsByGroupKey, completedTurnReviewsByEndItemId,
    interactionByTarget, noticeActionOwner, resolvingActionId,
    timelineGroupOpenByKey, timelineItemOpenById,
    handleTimelineGroupOpenChange, handleTimelineItemOpenChange,
    handleRespondInteraction, onOpenReview,
  ])

  if (loading && !session) return <SessionSkeleton />

  if (error && !session) {
    return (
      <div className="mx-auto flex h-full max-w-3xl items-center justify-center px-6">
        <Alert variant="destructive">
          <CircleAlert />
          <AlertTitle>{tSession("unavailable")}</AlertTitle>
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      </div>
    )
  }

  if (!session) return null

  const takeoverTarget = pendingTakeover ?? false
  const sourceErrorDialog = sourceErrorCode
    ? sourceErrorDialogContent(sourceErrorCode, tSession, runtimeLabel(sessionRuntimeType(session)))
    : null
  const dismissSourceErrorDialog = () => {
    const shouldLeaveSession = sourceErrorCode === "session_archived"
    setSourceErrorCode(null)
    if (shouldLeaveSession) replaceHome()
  }
  const takeoverAgent = session.runtimeName?.trim() || runtimeLabel(sessionRuntimeType(session))
  const takeoverDescription = (tSession.raw(
    takeoverTarget ? "takeoverEnableDescription" : "takeoverDisableDescription",
  ) as string[]).map((line) => line.replaceAll("{agent}", takeoverAgent))

  return (
    <div className="flex h-full min-h-0 flex-col overflow-hidden overscroll-none">
      {error ? (
        <Alert variant="destructive" className="mx-auto mt-4 w-[calc(100%-2rem)] max-w-3xl">
          <CircleAlert />
          <AlertTitle>{tSession("refreshFailed")}</AlertTitle>
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      ) : null}

      <div className="relative min-h-0 flex-1 overflow-hidden">
        <ScrollArea
          viewportRef={timelineRef}
          className="h-full"
          viewportProps={{ onScroll: handleTimelineScroll }}
        >
          <div
            ref={timelineContentRef}
            aria-busy={runtimeStatus === "waiting" || runtimeStatus === "pending" || runtimeStatus === "running"}
            className={cn(
              "mx-auto flex w-full min-w-0 max-w-[calc(48rem+2rem)] flex-col gap-3 overflow-hidden px-4 pb-44 pt-20",
            )}
            style={{ paddingBottom: timelineBottomPadding }}
          >
            {loadingOlder ? (
              <div className="flex justify-center py-2 text-muted-foreground">
                <Loader2 className="size-4 animate-spin" />
              </div>
            ) : null}
            {loading && !state ? <SessionSkeletonInline /> : null}
            {state &&
            timelineGroups.length === 0 &&
            detachedInteractions.length === 0 &&
            detachedNotifications.length === 0 &&
            blockingInteractionList.length === 0 ? (
              <p className="py-12 text-center text-sm text-muted-foreground">{tSession("noActivity")}</p>
            ) : null}
            <CodexReplyContext.Provider value={codexReplies}>
              <LastMessageEditContext.Provider value={lastEdit.action}>
                {timelineEntries}
              </LastMessageEditContext.Provider>
            </CodexReplyContext.Provider>
            {detachedInteractions.map((notice) => (
              <InteractionCard
                key={notice.noticeId}
                notice={notice}
                resolvingNoticeId={noticeActionOwner}
                resolvingActionId={resolvingActionId}
                onRespondInteraction={handleRespondInteraction}
              />
            ))}
            {detachedNotifications.map((notice) => (
              <NotificationCard key={notice.noticeId} notice={notice} />
            ))}
            {runtimeStatus === "waiting" || runtimeStatus === "pending" || runtimeStatus === "running" ? (
              <div className="flex items-center gap-2 text-sm text-muted-foreground">
                <Loader2 className="size-4 animate-spin" />
                <span>
                  {runtimeStatus === "waiting" || runtimeStatus === "pending"
                    ? tSession("runtimePending", { runtime: takeoverAgent })
                    : tSession("runtimeWorking", { runtime: takeoverAgent })}
                </span>
              </div>
            ) : null}
          </div>
        </ScrollArea>
        {showScrollBottom ? (
          <Button
            type="button"
            size="sm"
            variant="secondary"
            className="absolute left-1/2 z-30 h-8 -translate-x-1/2 gap-1.5 rounded-full border bg-background/95 px-3 shadow-lg backdrop-blur"
            style={{ bottom: scrollBottomButtonOffset }}
            onClick={scrollToBottom}
          >
            <ArrowDown data-icon="inline-start" />
            {tSession("bottom")}
          </Button>
        ) : null}
      </div>

      <div className="pointer-events-none absolute inset-x-0 bottom-0 z-10">
        <BlockingInteractionStack
          notices={blockingInteractionList}
          resolvingNoticeId={noticeActionOwner}
          resolvingActionId={resolvingActionId}
          onHeightChange={setBlockingInteractionStackHeight}
          onRespondInteraction={handleRespondInteraction}
        />
        <div ref={composerContainerRef} className="pointer-events-auto relative">
          {onOpenReview && turnReviewDisplay.activeReview ? (
            <SessionReviewTag files={turnReviewDisplay.activeReview.files} onReview={() => onOpenReview()} />
          ) : null}
          {sessionRuntimeScope?.runtimeType === "codex" && session.connectorStatus === "online" &&
            session.id === sessionId && !isLocalOptimisticSession && !session.archived ? (
            <CliUpdatePrompt compact key={JSON.stringify([session.connectorId, sessionRuntimeScope.runtimeId])}
              token={token} connectorId={session.connectorId} runtimeId={sessionRuntimeScope.runtimeId} />
          ) : null}
          {lastEdit.editor}
          {/* Keep the regular composer mounted so cancellation restores its text and uploads. */}
          <div hidden={Boolean(lastEdit.editor)}>
            <SessionComposer
              key={session.id}
              token={token}
              session={session}
              runtimeState={runtimeState}
              pendingInteractionCount={blockingInteractionCount}
              creatingSession={isLocalOptimisticSession}
              sending={sending}
              interrupting={interrupting}
              takeoverBusy={takeoverBusy}
              value={composerDraft}
              retryAction={composerDraftState.sessionId === session.id ? composerDraftState.submission?.action : undefined}
              selectionBusy={selectionOwner === session.id}
              readingCapabilities={live.loading}
              retryCapabilities={() => {
                recoverOpenCodeRef.current?.(session.id)
                live.retry()
              }}
              effectiveCapabilities={effectiveCapabilities}
              modelCatalog={openCode ? null : state?.catalogs.model ?? null}
              permissionCatalog={state?.catalogs.permission ?? null}
              runtimeCommands={runtimeCommands}
              commandsLoading={commandsLoading}
              commandsFailed={commandsFailed}
              onReloadCommands={reloadCommands}
              onCommandQueryChange={handleCommandQueryChange}
              onValueChange={setComposerDraft}
              onSelectionChange={handleSelectionChange}
              onSend={handleSend}
              onInterrupt={handleInterrupt}
              onCommand={handleSessionCommand}
              onToggleTakeover={() => setPendingTakeover(!session.takeover)}
            />
          </div>
        </div>
      </div>
      <Dialog
        open={pendingTakeover !== null}
        onOpenChange={(open: boolean) => {
          if (!open && !takeoverBusy) handleDismissTakeover()
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>
              {takeoverTarget ? tSession("takeoverEnableTitle") : tSession("takeoverDisableTitle")}
            </DialogTitle>
            <DialogDescription asChild>
              <ul className="flex list-disc flex-col gap-1 pl-5">
                {takeoverDescription.map((line) => (
                  <li key={line}>{line}</li>
                ))}
              </ul>
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={handleDismissTakeover} disabled={takeoverBusy}>
              {tCommon("cancel")}
            </Button>
            <Button onClick={handleConfirmTakeover} disabled={takeoverBusy}>
              {takeoverBusy ? <Loader2 className="size-4 animate-spin" /> : null}
              {takeoverTarget ? tSession("takeoverEnableConfirm") : tSession("takeoverDisableConfirm")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      <Dialog
        open={sourceErrorDialog !== null}
        onOpenChange={(open: boolean) => {
          if (!open) dismissSourceErrorDialog()
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{sourceErrorDialog?.title}</DialogTitle>
            <DialogDescription>{sourceErrorDialog?.description}</DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button onClick={dismissSourceErrorDialog}>{tCommon("gotIt")}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  )
}

function sessionSourceErrorCode(error: unknown): SessionSourceErrorCode | null {
  if (!isApiError(error)) return null
  if (
    error.code === "session_archived" ||
    error.code === "session_unavailable" ||
    error.code === "session_deleted" ||
    error.code === "session_missing"
  ) {
    return error.code
  }
  return null
}

function sourceAvailabilityFromError(
  code: SessionSourceErrorCode,
): SessionView["sourceAvailability"] {
  if (code === "session_archived") return "archived"
  if (code === "session_deleted") return "deleted"
  if (code === "session_missing") return "missing"
  return "unavailable"
}

function sourceErrorDialogContent(
  code: SessionSourceErrorCode,
  tSession: ReturnType<typeof useTranslations>,
  client: string,
): { title: string; description: string } {
  if (code === "session_archived") {
    return {
      title: tSession("sourceArchivedTitle", { client }),
      description: tSession("sourceArchivedDescription", { client }),
    }
  }
  if (code === "session_deleted") {
    return {
      title: tSession("sourceDeletedTitle", { client }),
      description: tSession("sourceDeletedDescription", { client }),
    }
  }
  if (code === "session_missing") {
    return {
      title: tSession("sourceMissingTitle", { client }),
      description: tSession("sourceMissingDescription", { client }),
    }
  }
  return {
    title: tSession("sourceUnavailableTitle", { client }),
    description: tSession("sourceUnavailableDescription", { client }),
  }
}

function sourceErrorMessage(
  code: SessionSourceErrorCode,
  tSession: ReturnType<typeof useTranslations>,
  client: string,
): string {
  return sourceErrorDialogContent(code, tSession, client).description
}

function BlockingInteractionStack({
  notices,
  resolvingNoticeId,
  resolvingActionId,
  onHeightChange,
  onRespondInteraction,
}: {
  notices: Notice[]
  resolvingNoticeId: string | null
  resolvingActionId: string | null
  onHeightChange: (height: number) => void
  onRespondInteraction: (noticeId: string, actionId: string, input?: Record<string, unknown>) => void
}) {
  const stackRef = React.useRef<HTMLDivElement | null>(null)

  React.useLayoutEffect(() => {
    const node = stackRef.current
    if (!node) return

    const publishHeight = () => {
      onHeightChange(Math.ceil(node.getBoundingClientRect().height))
    }

    publishHeight()
    const resizeObserver = new ResizeObserver(publishHeight)
    resizeObserver.observe(node)
    return () => {
      resizeObserver.disconnect()
    }
  }, [onHeightChange, notices.length])

  if (notices.length === 0) return null

  const activeNotice = notices[0]!
  const backingNotices = notices.slice(1, 4).reverse()

  return (
    <div ref={stackRef} className="pointer-events-auto mx-auto w-full max-w-[calc(48rem+2rem)] px-4 pb-1">
      <div className={cn("relative", backingNotices.length > 0 && "pt-4")}>
        {backingNotices.map((notice, index) => {
          const depth = backingNotices.length - index
          return (
            <div
              key={notice.noticeId}
              aria-hidden="true"
              className={cn(
                "pointer-events-none absolute inset-x-0 top-4 h-16 origin-top rounded-xl border bg-card shadow-sm",
                notice.severity === "error" ? "border-destructive/25" : "border-border/80",
              )}
              style={{
                transform: `translateY(-${depth * 8}px) scale(${1 - depth * 0.014})`,
                opacity: 1 - depth * 0.16,
              }}
            />
          )
        })}
        <div className="relative max-h-[38vh] overflow-y-auto rounded-xl shadow-lg shadow-background/20">
          <InteractionCard
            notice={activeNotice}
            resolvingNoticeId={resolvingNoticeId}
            resolvingActionId={resolvingActionId}
            onRespondInteraction={onRespondInteraction}
          />
        </div>
      </div>
    </div>
  )
}

export type TimelineSingleGroup = {
  kind: "single"
  item: TimelineItem
}

export type TimelineToolRunGroup = {
  kind: "tool-run"
  key: string
  items: TimelineItem[]
}

export type TimelineReconnectGroup = {
  kind: "reconnect"
  key: string
  items: TimelineItem[]
}

export type TimelineAgentCallGroup = {
  kind: "agent-calls"
  key: string
  parentItemId: string
  items: TimelineItem[]
}

export type TimelineGroup = TimelineSingleGroup | TimelineToolRunGroup | TimelineReconnectGroup | TimelineAgentCallGroup

export function timelineGroupKey(group: TimelineGroup): string {
  return group.kind === "single" ? group.item.id : group.key
}

function timelineGroupItems(group: TimelineGroup): TimelineItem[] {
  return group.kind === "single" ? [group.item] : group.items
}

function buildTurnActionsByGroupKey(
  groups: TimelineGroup[],
  suppressLatestTurn: boolean,
): Map<string, TurnAction> {
  const actions = new Map<string, TurnAction>()
  let copyParts: string[] = []
  let itemIds: string[] = []
  let endGroupKey: string | null = null
  let turnOpen = false

  const commitTurn = () => {
    if (endGroupKey && itemIds.length > 0) {
      actions.set(endGroupKey, {
        copyText: copyParts.join("\n\n").trim(),
        itemIds: [...new Set(itemIds)],
      })
    }
    copyParts = []
    itemIds = []
    endGroupKey = null
    turnOpen = false
  }

  for (const group of groups) {
    const items = timelineGroupItems(group)
    const startsTurn = items.some((item) => item.type === "message" && item.role === "user")
    if (startsTurn) {
      commitTurn()
      turnOpen = true
    }
    const replies = items.filter((item) => item.type === "message" && item.role === "assistant")
    if (replies.length > 0 && !turnOpen) turnOpen = true
    if (!turnOpen) continue
    endGroupKey = timelineGroupKey(group)
    for (const item of replies) {
      itemIds.push(item.id)
      const text = stripInjectedAttachmentMentions(messageText(item), item).trim()
      if (text) copyParts.push(text)
    }
  }
  if (!suppressLatestTurn) commitTurn()
  return actions
}

export function groupTimelineItems(items: TimelineItem[], interactionTargetIds: Set<string>): TimelineGroup[] {
  const groups: TimelineGroup[] = []
  let pendingTools: TimelineItem[] = []
  let pendingReconnects: TimelineItem[] = []
  let pendingAgentCalls: TimelineItem[] = []
  let pendingAgentParentId: string | null = null

  const flushTools = () => {
    if (pendingTools.length >= 2) {
      groups.push({
        kind: "tool-run",
        key: `tool-run:${pendingTools[0]?.id ?? "unknown"}`,
        items: pendingTools,
      })
    } else {
      for (const item of pendingTools) groups.push({ kind: "single", item })
    }
    pendingTools = []
  }

  const flushReconnects = () => {
    if (pendingReconnects.length >= 2) {
      groups.push({
        kind: "reconnect",
        key: `reconnect:${pendingReconnects[0]?.id ?? "unknown"}`,
        items: pendingReconnects,
      })
    } else {
      for (const item of pendingReconnects) groups.push({ kind: "single", item })
    }
    pendingReconnects = []
  }

  const flushAgentCalls = () => {
    if (pendingAgentCalls.length >= 2 && pendingAgentParentId) {
      groups.push({
        kind: "agent-calls",
        key: `agent-calls:${pendingAgentParentId}:${pendingAgentCalls[0]?.id ?? "unknown"}`,
        parentItemId: pendingAgentParentId,
        items: pendingAgentCalls,
      })
    } else {
      for (const item of pendingAgentCalls) groups.push({ kind: "single", item })
    }
    pendingAgentCalls = []
    pendingAgentParentId = null
  }

  for (const item of items) {
    const agentParentId = nestedAgentParentId(item)
    if (agentParentId && !interactionTargetIds.has(item.id)) {
      flushReconnects()
      flushTools()
      if (pendingAgentParentId && pendingAgentParentId !== agentParentId) {
        flushAgentCalls()
      }
      pendingAgentParentId = agentParentId
      pendingAgentCalls.push(item)
      continue
    }
    flushAgentCalls()
    if (isReconnectErrorItem(item) && !interactionTargetIds.has(item.id)) {
      flushTools()
      pendingReconnects.push(item)
      continue
    }
    flushReconnects()
    if (isToolRunBarItem(item) && !interactionTargetIds.has(item.id)) {
      pendingTools.push(item)
      continue
    }
    flushTools()
    groups.push({ kind: "single", item })
  }
  flushAgentCalls()
  flushReconnects()
  flushTools()
  return groups
}

function nestedAgentParentId(item: TimelineItem): string | null {
  if (item.type !== "tool" || textOf(item.content.kind) !== "agent_call") return null
  return textOf(item.content.parentItemId)
}

function isReconnectErrorItem(item: TimelineItem): boolean {
  return item.type === "system" && item.status === "failed" && reconnectMessage(item) !== null
}

function reconnectMessage(item: TimelineItem): string | null {
  const details = recordOf(item.content.details)
  const error = recordOf(details?.error)
  const message =
    textOf(error?.message) ||
    textOf(details?.message) ||
    textOf(item.content.message) ||
    textOf(item.content.text)
  if (!message || !/^Reconnecting\.\.\./.test(message)) return null
  return message
}

function reconnectAttempt(message: string): string | null {
  return message.match(/(\d+\s*\/\s*\d+)/)?.[1]?.replace(/\s+/g, "") ?? null
}

function recordOf(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : null
}

function isToolRunBarItem(item: TimelineItem): boolean {
  if (item.type === "system" && textOf(item.content.kind) === "reasoning") return true
  if (item.type === "tool") return true
  if (item.type !== "artifact") return false
  return (item.content.kind ?? "artifact") !== "diff"
}

export function TimelineGroupEntry({
  group,
  token,
  session,
  interactionByTarget,
  resolvingNoticeId,
  resolvingActionId,
  groupOpen,
  itemOpenById,
  readOnly = false,
  attachmentUrl,
  onGroupOpenChange,
  onItemOpenChange,
  onRespondInteraction,
}: {
  group: TimelineGroup
  token: string
  session: SessionView
  interactionByTarget: ReadonlyMap<string | null, Notice>
  resolvingNoticeId: string | null
  resolvingActionId: string | null
  groupOpen: boolean
  itemOpenById: Record<string, boolean>
  readOnly?: boolean
  attachmentUrl?: (fileId: string) => string
  onGroupOpenChange?: (open: boolean) => void
  onItemOpenChange: (itemId: string, open: boolean) => void
  onRespondInteraction: (noticeId: string, actionId: string, input?: Record<string, unknown>) => void
}) {
  if (group.kind === "reconnect") {
    return (
      <ReconnectGroup
        group={group}
        open={groupOpen}
        onOpenChange={onGroupOpenChange}
      />
    )
  }
  if (group.kind === "tool-run") {
    return (
      <ToolRunGroup
        group={group}
        token={token}
        session={session}
        interactionByTarget={interactionByTarget}
        resolvingNoticeId={resolvingNoticeId}
        resolvingActionId={resolvingActionId}
        open={groupOpen}
        itemOpenById={itemOpenById}
        readOnly={readOnly}
        attachmentUrl={attachmentUrl}
        onOpenChange={onGroupOpenChange}
        onItemOpenChange={onItemOpenChange}
        onRespondInteraction={onRespondInteraction}
      />
    )
  }
  if (group.kind === "agent-calls") {
    return (
      <AgentCallGroup
        group={group}
        token={token}
        session={session}
        interactionByTarget={interactionByTarget}
        resolvingNoticeId={resolvingNoticeId}
        resolvingActionId={resolvingActionId}
        open={groupOpen}
        itemOpenById={itemOpenById}
        readOnly={readOnly}
        attachmentUrl={attachmentUrl}
        onOpenChange={onGroupOpenChange}
        onItemOpenChange={onItemOpenChange}
        onRespondInteraction={onRespondInteraction}
      />
    )
  }
  return (
    <TimelineEntry
      token={token}
      session={session}
      item={group.item}
      interaction={interactionByTarget.get(group.item.id)}
      resolvingNoticeId={resolvingNoticeId}
      resolvingActionId={resolvingActionId}
      toolOpen={itemOpenById[group.item.id] ?? false}
      readOnly={readOnly}
      attachmentUrl={attachmentUrl}
      onToolOpenChange={(open) => onItemOpenChange(group.item.id, open)}
      onRespondInteraction={onRespondInteraction}
    />
  )
}

function ReconnectGroup({
  group,
  open,
  onOpenChange,
}: {
  group: TimelineReconnectGroup
  open: boolean
  onOpenChange?: (open: boolean) => void
}) {
  const tSession = useTranslations("dashboard.session")
  const attempts = group.items
    .map((item) => reconnectMessage(item))
    .filter((message): message is string => Boolean(message))
    .map(reconnectAttempt)
    .filter((attempt): attempt is string => Boolean(attempt))
  const firstAttempt = attempts[0]
  const lastAttempt = attempts[attempts.length - 1]
  const attemptRange = firstAttempt && lastAttempt && firstAttempt !== lastAttempt
    ? `${firstAttempt}–${lastAttempt}`
    : lastAttempt ?? String(group.items.length)
  const title = tSession("reconnectSummary", { count: group.items.length, attempts: attemptRange })

  return (
    <Collapsible open={open} onOpenChange={onOpenChange} className="min-w-0 max-w-full overflow-hidden">
      <div className="flex min-w-0 max-w-full flex-col gap-2 overflow-hidden">
        <CollapsibleTrigger asChild>
          <Marker asChild className="w-full">
            <button type="button" className="text-left">
              <ChevronDown className="shrink-0 -rotate-90 transition-transform group-data-[state=open]/marker:rotate-0" />
              <MarkerIcon>
                <WifiOff />
              </MarkerIcon>
              <MarkerContent className="code-mono text-sm">{title}</MarkerContent>
            </button>
          </Marker>
        </CollapsibleTrigger>
        <CollapsibleContent className="min-w-0 max-w-full overflow-hidden">
          <div className="flex flex-col gap-2">
            {group.items.map((item) => (
              <JsonBlock key={item.id} value={item} />
            ))}
          </div>
        </CollapsibleContent>
      </div>
    </Collapsible>
  )
}

function ToolRunGroup({
  group,
  token,
  session,
  interactionByTarget,
  resolvingNoticeId,
  resolvingActionId,
  open,
  itemOpenById,
  readOnly,
  attachmentUrl,
  onOpenChange,
  onItemOpenChange,
  onRespondInteraction,
}: {
  group: TimelineToolRunGroup
  token: string
  session: SessionView
  interactionByTarget: ReadonlyMap<string | null, Notice>
  resolvingNoticeId: string | null
  resolvingActionId: string | null
  open: boolean
  itemOpenById: Record<string, boolean>
  readOnly: boolean
  attachmentUrl?: (fileId: string) => string
  onOpenChange?: (open: boolean) => void
  onItemOpenChange: (itemId: string, open: boolean) => void
  onRespondInteraction: (noticeId: string, actionId: string, input?: Record<string, unknown>) => void
}) {
  const tSession = useTranslations("dashboard.session")
  const summary = toolRunSummary(group.items, tSession)
  const status = toolRunStatus(group.items)

  return (
    <Collapsible open={open} onOpenChange={onOpenChange} className="min-w-0 max-w-full overflow-hidden">
      <div className="flex min-w-0 max-w-full flex-col gap-2 overflow-hidden">
        <CollapsibleTrigger asChild>
          <Marker asChild className="w-full">
            <button type="button" className="text-left">
              <ToolMarkerRowContent
                collapsible
                kind="tool"
                status={status}
                title={summary}
              />
            </button>
          </Marker>
        </CollapsibleTrigger>
        <CollapsibleContent className="min-w-0 max-w-full overflow-hidden">
          <div className="flex flex-col gap-2">
            {group.items.map((item) => (
              <TimelineEntry
                key={item.id}
                token={token}
                session={session}
                item={item}
                interaction={interactionByTarget.get(item.id)}
                resolvingNoticeId={resolvingNoticeId}
                resolvingActionId={resolvingActionId}
                toolOpen={itemOpenById[item.id] ?? false}
                readOnly={readOnly}
                attachmentUrl={attachmentUrl}
                onToolOpenChange={(open) => onItemOpenChange(item.id, open)}
                onRespondInteraction={onRespondInteraction}
              />
            ))}
          </div>
        </CollapsibleContent>
      </div>
    </Collapsible>
  )
}

function AgentCallGroup({
  group,
  token,
  session,
  interactionByTarget,
  resolvingNoticeId,
  resolvingActionId,
  open,
  itemOpenById,
  readOnly,
  attachmentUrl,
  onOpenChange,
  onItemOpenChange,
  onRespondInteraction,
}: {
  group: TimelineAgentCallGroup
  token: string
  session: SessionView
  interactionByTarget: ReadonlyMap<string | null, Notice>
  resolvingNoticeId: string | null
  resolvingActionId: string | null
  open: boolean
  itemOpenById: Record<string, boolean>
  readOnly: boolean
  attachmentUrl?: (fileId: string) => string
  onOpenChange?: (open: boolean) => void
  onItemOpenChange: (itemId: string, open: boolean) => void
  onRespondInteraction: (noticeId: string, actionId: string, input?: Record<string, unknown>) => void
}) {
  const tSession = useTranslations("dashboard.session")
  const status = toolRunStatus(group.items)

  return (
    <Collapsible open={open} onOpenChange={onOpenChange} className="min-w-0 max-w-full overflow-hidden">
      <div className="flex min-w-0 max-w-full flex-col gap-2 overflow-hidden">
        <CollapsibleTrigger asChild>
          <Marker asChild className="w-full">
            <button type="button" className="text-left">
              <ToolMarkerRowContent
                collapsible
                kind="agent_call"
                status={status}
                title={tSession("agentCallGroupSummary", { count: group.items.length })}
              />
            </button>
          </Marker>
        </CollapsibleTrigger>
        <CollapsibleContent className="min-w-0 max-w-full overflow-hidden">
          <div className="flex flex-col gap-2">
            {group.items.map((item) => (
              <TimelineEntry
                key={item.id}
                token={token}
                session={session}
                item={item}
                interaction={interactionByTarget.get(item.id)}
                resolvingNoticeId={resolvingNoticeId}
                resolvingActionId={resolvingActionId}
                nestedAgentCall
                toolOpen={itemOpenById[item.id] ?? false}
                readOnly={readOnly}
                attachmentUrl={attachmentUrl}
                onToolOpenChange={(open) => onItemOpenChange(item.id, open)}
                onRespondInteraction={onRespondInteraction}
              />
            ))}
          </div>
        </CollapsibleContent>
      </div>
    </Collapsible>
  )
}

function toolRunStatus(items: TimelineItem[]): TimelineItem["status"] {
  if (items.some((item) => timelineItemStatusIsActive(item.status))) return "running"
  return "done"
}

function toolRunSummary(
  items: TimelineItem[],
  tSession: (key: string, values?: Record<string, string | number>) => string,
): string {
  const counts = timelineRunCounts(items)

  const parts: string[] = []
  if (counts.reasoning > 0) parts.push(tSession("toolSummaryReasoning", { count: counts.reasoning }))
  if (counts.tools > 0) parts.push(tSession("toolSummaryTools", { count: counts.tools }))
  return parts.length > 0 ? parts.join(", ") : tSession("toolSummaryItems", { count: items.length })
}

function mergeSessionEvent(
  current: SessionRemoteState | null,
  event: ProtocolEventEnvelope,
): SessionRemoteState | null {
  if (!current) return current

  const session = event.type === "session.meta.updated"
    ? readPayloadValue<SessionView>(event.payload.session)
    : null
  const runtimeState = event.type === "runtime.state.updated"
    ? readPayloadValue<SessionRuntimeState>(event.payload.state)
    : null
  const item = event.type === "timeline.item_created" || event.type === "timeline.item_updated"
    ? readPayloadValue<TimelineItem>(event.payload.item)
    : null
  const timelineSnapshot = event.type === "timeline.snapshot" && Array.isArray(event.payload.items)
    ? event.payload.items.filter(isTimelineItem)
    : null
  const notice = event.type === "runtime.notice.updated"
    ? readPayloadValue<Notice>(event.payload.notice)
    : null
  const noticeSnapshot = event.type === "runtime.notice.snapshot" && Array.isArray(event.payload.notices)
    ? event.payload.notices.filter(isNotice)
    : null
  const capabilitySet = event.type === "runtime.capability.updated"
    ? readPayloadValue<ProtocolCapabilitySet>(event.payload.capabilitySet)
    : null
  const catalogUpdate = event.type === "runtime.catalog.updated"
    ? catalogUpdateFromEvent(event)
    : null

  const nextNotices = noticeSnapshot
    ? noticeSnapshot
    : notice
      ? mergeNotices(current.notices, [notice])
      : current.notices
  const nextItems = timelineSnapshot
    ? mergeTimelineSnapshot(
        current.items,
        current.nextSeq,
        timelineSnapshot,
        event.sequence,
      ).items
    : item
      ? mergeTimelineItems(current.items, [item])
      : current.items
  const timelineResetVersion = nextTimelineResetVersion(
    current.timelineResetVersion,
    timelineSnapshot !== null,
  )
  const acceptsSession = Boolean(session && session.updatedSeq >= current.session.updatedSeq)
  const nextSession = acceptsSession && session && !sessionSemanticallyEqual(current.session, session)
    ? session
    : current.session
  const acceptsRuntimeState = Boolean(
    runtimeState &&
      runtimeState.sessionId === current.session.id &&
      runtimeState.updatedSeq >= (current.state?.updatedSeq ?? 0),
  )
  if (session || runtimeState) {
    console.info("[session_status_trace]", {
      layer: "frontend-event",
      sessionId: event.sessionId,
      eventType: event.type,
      eventId: event.eventId,
      eventSequence: event.sequence,
      currentSessionStatus: current.session.status,
      incomingSessionStatus: session?.status ?? null,
      currentRuntimeStatus: current.state?.status ?? null,
      incomingRuntimeStatus: runtimeState?.status ?? null,
      incomingRuntimeSource: runtimeState?.metadata?.source ?? null,
      currentSessionUpdatedSeq: current.session.updatedSeq,
      incomingSessionUpdatedSeq: session?.updatedSeq ?? null,
      currentRuntimeUpdatedSeq: current.state?.updatedSeq ?? null,
      incomingRuntimeUpdatedSeq: runtimeState?.updatedSeq ?? null,
      acceptsSession,
      acceptsRuntimeState,
    })
  }
  const nextRuntimeState =
    acceptsRuntimeState &&
    runtimeState &&
    !runtimeStatesSemanticallyEqual(current.state ?? null, runtimeState)
      ? runtimeState
      : current.state
  const nextEffectiveCapabilities = mergeEffectiveCapabilities(
    current.effectiveCapabilities,
    capabilitySet,
  )
  const nextCatalogs = catalogUpdate && !catalogsSemanticallyEqual(current.catalogs[catalogUpdate.catalogType], catalogUpdate.catalog)
    ? {
        ...current.catalogs,
        [catalogUpdate.catalogType]: catalogUpdate.catalog,
      }
    : current.catalogs
  const nextSeq = Math.max(current.nextSeq, event.sequence)
  const nextEventCursor = event.sequence >= current.nextSeq ? event.cursor : current.eventCursor

  if (
    nextSession === current.session &&
    nextRuntimeState === current.state &&
    nextItems === current.items &&
    nextNotices === current.notices &&
    nextEffectiveCapabilities === current.effectiveCapabilities &&
    nextCatalogs === current.catalogs &&
    nextSeq === current.nextSeq &&
    timelineResetVersion === current.timelineResetVersion &&
    nextEventCursor === current.eventCursor
  ) {
    return current
  }

  return {
    ...current,
    session: nextSession,
    state: nextRuntimeState,
    items: nextItems,
    notices: nextNotices,
    nextSeq,
    timelineResetVersion,
    eventCursor: nextEventCursor,
    effectiveCapabilities: nextEffectiveCapabilities,
    catalogs: nextCatalogs,
    serverTime: event.emittedAt ?? current.serverTime,
  }
}

function sessionEventCanUpdateState(event: ProtocolEventEnvelope): boolean {
  return (
    event.type === "session.meta.updated" ||
    event.type === "runtime.state.updated" ||
    event.type === "runtime.capability.updated" ||
    event.type === "runtime.catalog.updated" ||
    event.type === "runtime.notice.updated" ||
    event.type === "runtime.notice.snapshot" ||
    event.type === "timeline.item_created" ||
    event.type === "timeline.item_updated" ||
    event.type === "timeline.snapshot"
  )
}

function catalogUpdateFromEvent(
  event: ProtocolEventEnvelope,
): { catalogType: "model"; catalog: ProtocolModelCatalog } | { catalogType: "permission"; catalog: ProtocolPermissionCatalog } | null {
  if (event.payload.catalogType === "model") {
    const catalog = readPayloadValue<ProtocolModelCatalog>(event.payload.catalog)
    return catalog ? { catalogType: "model", catalog } : null
  }
  if (event.payload.catalogType === "permission") {
    const catalog = readPayloadValue<ProtocolPermissionCatalog>(event.payload.catalog)
    return catalog ? { catalogType: "permission", catalog } : null
  }
  return null
}

function catalogsSemanticallyEqual(
  left: unknown,
  right: ProtocolModelCatalog | ProtocolPermissionCatalog,
): boolean {
  if (!left) return false
  return stableStringify(left) === stableStringify(right)
}

function sessionSemanticallyEqual(left: SessionView, right: SessionView): boolean {
  return stableStringify({
    id: left.id,
    connectorId: left.connectorId,
    connectorStatus: left.connectorStatus,
    runtime: left.runtime,
    externalSessionId: left.externalSessionId,
    title: left.title,
    cwd: left.cwd,
    status: left.status,
    takeover: left.takeover,
    pinned: left.pinned,
    pinnedAt: left.pinnedAt,
    archived: left.archived,
    archivedAt: left.archivedAt,
    unread: left.unread,
    lastReadSeq: left.lastReadSeq,
    lastSyncedAt: left.lastSyncedAt,
    sourceObservedAt: left.sourceObservedAt,
    lastActivityAt: left.lastActivityAt,
    lastItemAt: left.lastItemAt,
    lastItemOrderSeq: left.lastItemOrderSeq,
    sortAt: left.sortAt,
    effectiveRunMode: left.effectiveRunMode,
    runtimeSettings: left.runtimeSettings,
    runtimeSettingsOverride: left.runtimeSettingsOverride,
  }) === stableStringify({
    id: right.id,
    connectorId: right.connectorId,
    connectorStatus: right.connectorStatus,
    runtime: right.runtime,
    externalSessionId: right.externalSessionId,
    title: right.title,
    cwd: right.cwd,
    status: right.status,
    takeover: right.takeover,
    pinned: right.pinned,
    pinnedAt: right.pinnedAt,
    archived: right.archived,
    archivedAt: right.archivedAt,
    unread: right.unread,
    lastReadSeq: right.lastReadSeq,
    lastSyncedAt: right.lastSyncedAt,
    sourceObservedAt: right.sourceObservedAt,
    lastActivityAt: right.lastActivityAt,
    lastItemAt: right.lastItemAt,
    lastItemOrderSeq: right.lastItemOrderSeq,
    sortAt: right.sortAt,
    effectiveRunMode: right.effectiveRunMode,
    runtimeSettings: right.runtimeSettings,
    runtimeSettingsOverride: right.runtimeSettingsOverride,
  })
}

function runtimeStatesSemanticallyEqual(
  left: SessionRuntimeState | null,
  right: SessionRuntimeState,
): boolean {
  if (!left) return false
  if (left.runtime === "opencode" && ["processActive", "inboxCount", "blockingPending"]
    .some((key) => left.metadata?.[key] !== right.metadata?.[key])) return false
  return stableStringify({
    sessionId: left.sessionId,
    runtime: left.runtime,
    externalSessionId: left.externalSessionId,
    status: left.status,
    selections: left.selections,
    statusReason: left.statusReason,
    error: left.error,
  }) === stableStringify({
    sessionId: right.sessionId,
    runtime: right.runtime,
    externalSessionId: right.externalSessionId,
    status: right.status,
    selections: right.selections,
    statusReason: right.statusReason,
    error: right.error,
  })
}

function effectiveRuntimeStatus(
  runtimeState: SessionRuntimeState | null | undefined,
  session: SessionView | null | undefined,
): RuntimeStatusValue {
  if (runtimeState) return runtimeState.status
  if (session?.connectorStatus === "offline") return "disconnected"
  return session?.status ?? "idle"
}

function mergeNotices(current: Notice[], incoming: Notice[]): Notice[] {
  if (incoming.length === 0) return current
  const byId = new Map(current.map((notice) => [notice.noticeId, notice]))
  for (const notice of incoming) {
    const existing = byId.get(notice.noticeId)
    if (!existing || existing.updatedSeq <= notice.updatedSeq) byId.set(notice.noticeId, notice)
  }
  return Array.from(byId.values()).sort((a, b) => a.updatedSeq - b.updatedSeq || a.noticeId.localeCompare(b.noticeId))
}

function parseProtocolEvent(data: string): ProtocolEventEnvelope | null {
  try {
    const event = JSON.parse(data) as Partial<ProtocolEventEnvelope>
    if (!event || typeof event.type !== "string") return null
    if (event.type === "keepalive") return null
    if (
      event.protocolVersion !== "1.0" ||
      typeof event.eventId !== "string" ||
      typeof event.emittedAt !== "string" ||
      typeof event.sessionId !== "string" ||
      typeof event.sequence !== "number" ||
      typeof event.cursor !== "string"
    ) {
      return null
    }
    return {
      protocolVersion: event.protocolVersion,
      eventId: event.eventId,
      sequence: event.sequence,
      cursor: event.cursor,
      type: event.type,
      sessionId: event.sessionId,
      emittedAt: event.emittedAt,
      payload: event.payload ?? {},
    }
  } catch {
    return null
  }
}

function cursorSequence(cursor: string | null | undefined): number {
  if (!cursor) return 0
  const raw = cursor.startsWith("seq:") ? cursor.slice(4) : cursor
  const value = Number(raw)
  return Number.isFinite(value) ? value : 0
}

function readPayloadValue<T>(value: unknown): T | null {
  return value && typeof value === "object" ? value as T : null
}

function isTimelineItem(value: unknown): value is TimelineItem {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false
  const item = value as Partial<TimelineItem>
  return typeof item.id === "string" && typeof item.updatedSeq === "number"
}

function isNotice(value: unknown): value is Notice {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false
  const notice = value as Partial<Notice>
  return typeof notice.noticeId === "string" && typeof notice.updatedSeq === "number"
}

function openInteractions(notices: Notice[], _sessionId?: string): Notice[] {
  return notices.filter((notice) =>
    notice.type === "interaction" && (
      notice.status === "open" ||
      notice.status === "responding" ||
      notice.status === "response_accepted" ||
      notice.status === "resolving" ||
      notice.status === "failed"
    ),
  )
}

function openNotifications(notices: Notice[]): Notice[] {
  return notices.filter((notice) => notice.type === "notification" && notice.status === "open")
}

function blockingInteractions(notices: Notice[], sessionId: string): Notice[] {
  return openInteractions(notices).filter((notice) => isSessionBlockingInteraction(notice, sessionId))
}

function isSessionBlockingInteraction(notice: Notice, sessionId: string): boolean {
  // Older Connectors marked terminal, non-actionable failures as blocking.
  // Keep the error visible without bypassing real approvals or input requests.
  if (notice.type === "interaction" && notice.interactionType === "execution_error" &&
    notice.responseRequired === false && notice.actions?.length === 0) return false
  return notice.blocking?.scope === "session" && notice.blocking.targetId === sessionId
}

function rpcErrorRemovesNotice(code: string | undefined): boolean {
  return (
    code === "not_found" ||
    code === "notice_not_found" ||
    code === "interaction_not_found" ||
    code === "request_not_found" ||
    code === "approval_not_found"
  )
}

function noticeTimelineTargetId(notice: Notice): string | null {
  const timelineItemId = notice.source.timelineItemId
  if (typeof timelineItemId === "string" && timelineItemId) return timelineItemId
  const contextTimelineItemId = notice.context.timelineItemId
  if (typeof contextTimelineItemId === "string" && contextTimelineItemId) return contextTimelineItemId
  return null
}
