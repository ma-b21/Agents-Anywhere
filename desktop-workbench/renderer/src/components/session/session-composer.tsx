"use client"

import * as React from "react"
import { ArrowUp, Check, ChevronDown, Loader2, Square } from "lucide-react"

import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { Switch } from "@/components/ui/switch"
import { Textarea } from "@/components/ui/textarea"
import {
  AttachmentButton,
  AttachmentPreviewList,
  DragOverlay,
  useAttachments,
  type AttachedFile,
} from "@/components/attachment-input"
import { cn } from "@/lib/utils"
import type {
  ProtocolCapabilitySet,
  ProtocolModelCatalog,
  ProtocolPermissionCatalog,
  RuntimeCommand,
  RuntimeStatusValue,
  SessionRuntimeState,
  SessionView,
} from "@/features/dashboard/types"
import { useTranslations } from "next-intl"
import {
  catalogItemDisabledReason,
  catalogItemEnabled,
  catalogI18nText,
  modelCatalogDisplayName,
  modelIdsForSelectionId,
  permissionIdForSelectionId,
  selectionIdForModelCatalog,
  selectionIdForPermissionCatalog,
} from "@/components/session/catalog-selection"
import { openCodeCommand } from "@/components/session/opencode-selections"
import { OpenCodePicker } from "@/components/session/opencode-picker"
import { SelectionSettingsDrawer } from "@/components/session/selection-settings-drawer"
import { CAPABILITY, capabilityIsUsable, findCapability, attachmentMimeTypes } from "@/components/session/capabilities"
import { sessionMessageAction, type SessionMessageAction } from "@/components/session/session-message-action"
import { useElementWidth } from "@/hooks/use-element-width"
import { sessionRuntimeId, sessionRuntimeType } from "@/features/dashboard/runtime-instances"

export type { AttachedFile }

export function SessionComposer({
  token,
  session,
  runtimeState,
  pendingInteractionCount,
  creatingSession = false,
  sending,
  interrupting,
  takeoverBusy,
  selectionBusy = false,
  readingCapabilities = false,
  retryCapabilities,
  value,
  retryAction,
  effectiveCapabilities,
  modelCatalog,
  permissionCatalog,
  runtimeCommands,
  commandsLoading = false,
  commandsFailed = false,
  onReloadCommands,
  onCommandQueryChange,
  onValueChange,
  onSelectionChange,
  onSend,
  onInterrupt,
  onCommand,
  onToggleTakeover,
}: {
  token: string
  session: SessionView
  runtimeState?: SessionRuntimeState | null
  pendingInteractionCount: number
  creatingSession?: boolean
  sending: boolean
  interrupting: boolean
  takeoverBusy: boolean
  selectionBusy?: boolean
  readingCapabilities?: boolean
  retryCapabilities?: () => void
  value: string
  retryAction?: SessionMessageAction
  effectiveCapabilities: ProtocolCapabilitySet | null
  modelCatalog: ProtocolModelCatalog | null
  permissionCatalog: ProtocolPermissionCatalog | null
  runtimeCommands: RuntimeCommand[]
  commandsLoading?: boolean
  commandsFailed?: boolean
  onReloadCommands?: () => void
  onCommandQueryChange: (query: string | null) => void
  onValueChange: (value: string) => void
  onSelectionChange: (selections: { model?: string; permission?: string; agent?: string }) => Promise<boolean>
  onSend: (
    content: string,
    attachments: AttachedFile[],
    selections: { model?: string; permission?: string; agent?: string },
    action: SessionMessageAction,
  ) => Promise<boolean>
  onInterrupt: () => void
  onCommand: (command: string, options: { args: string[]; raw: string }) => Promise<boolean>
  onToggleTakeover: () => void
}) {
  const tSession = useTranslations("dashboard.session")
  const tNew = useTranslations("dashboard.new")
  const oc = useTranslations("opencode")
  const composerRef = React.useRef<HTMLDivElement | null>(null)
  const valueRef = React.useRef(value)
  valueRef.current = value
  const submittingRef = React.useRef(false)
  const mountedRef = React.useRef(true)
  const draftRevisionRef = React.useRef(0)
  React.useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])
  const composerWidth = useElementWidth(composerRef)
  const runtimeStatus = effectiveRuntimeStatus(runtimeState, session)
  const runtimeSelections = runtimeState?.selections ?? {}
  const openCode = sessionRuntimeType(session) === "opencode"
  const dsh = sessionRuntimeType(session) === "dsh"
  const actualModel = runtimeState?.metadata.modelSelection as { provider?: string; model?: string; reasoningEffort?: string } | undefined
  const actualPermission = runtimeState?.metadata.permissionPreset as { id?: string; name?: string } | undefined
  const runtimeScope = {
    runtimeId: sessionRuntimeId(session),
    runtimeType: sessionRuntimeType(session),
  }
  const isRunning = runtimeStatus === "running"
  const isWaitingApproval = runtimeStatus === "waiting_approval"
  const isBlocked = runtimeStatus === "blocked"
  const isStopping = runtimeStatus === "stopping"
  const isWaiting = runtimeStatus === "waiting" || runtimeStatus === "pending"
  const isError = runtimeStatus === "error"
  const isDisconnected = runtimeStatus === "disconnected"
  const sourceUnavailable = session.archived
  const connectorOnline = session.connectorStatus === "online"
  const acceptsUserInput =
    connectorOnline &&
    !sourceUnavailable &&
    !isDisconnected &&
    !isWaiting &&
    !isStopping &&
    !isWaitingApproval &&
    !isBlocked &&
    session.takeover &&
    pendingInteractionCount === 0
  const canUseSendMessage = capabilityIsUsable(effectiveCapabilities, CAPABILITY.sendMessage, runtimeScope)
  const canUseSteer = capabilityIsUsable(effectiveCapabilities, CAPABILITY.steer, runtimeScope)
  const messageAction = sessionMessageAction({ status: runtimeStatus, canSendMessage: canUseSendMessage, canSteer: canUseSteer, retryAction })
  const canUseInterrupt = capabilityIsUsable(effectiveCapabilities, CAPABILITY.interrupt, runtimeScope)
  const interruptCapability = findCapability(effectiveCapabilities, CAPABILITY.interrupt, runtimeScope)
  const canUseModelCatalog = capabilityIsUsable(effectiveCapabilities, CAPABILITY.modelCatalog, runtimeScope)
  const canUsePermissionCatalog = capabilityIsUsable(
    effectiveCapabilities,
    CAPABILITY.permissionCatalog,
    runtimeScope,
  )
  const canUseEffortCatalog = capabilityIsUsable(effectiveCapabilities, CAPABILITY.effortCatalog, runtimeScope)
  const canUseAttachments = capabilityIsUsable(effectiveCapabilities, CAPABILITY.attachment, runtimeScope)
  const allowedMimeTypes = React.useMemo(() => attachmentMimeTypes(effectiveCapabilities, runtimeScope), [effectiveCapabilities, runtimeScope])
  const {
    attachments,
    attachmentsAllowed,
    attachmentError,
    isDragging,
    uploadsPending,
    uploadFailed,
    allUploaded,
    add,
    remove,
    clear,
    onDragEnter,
    onDragLeave,
    onDragOver,
    onDrop,
  } = useAttachments({ sessionId: creatingSession ? undefined : session.id, token, enabled: canUseAttachments, allowedMimeTypes, maxTotalBytes: openCode ? 1024 * 1024 : undefined })
  const canSend =
    messageAction !== null &&
    !selectionBusy &&
    !creatingSession &&
    !sending &&
    !interrupting &&
    acceptsUserInput
  const canRunCommand = !selectionBusy && !creatingSession && !sending && !interrupting && acceptsUserInput &&
    !commandsFailed && (!openCode || (!commandsLoading && capabilityIsUsable(effectiveCapabilities, CAPABILITY.commands, runtimeScope))) &&
    (runtimeStatus === "idle" || runtimeStatus === "error")
  const hasInput = value.trim().length > 0 || attachments.length > 0
  const attachmentsReady = attachmentsAllowed && (attachments.length === 0 || (allUploaded && !uploadsPending && !uploadFailed))
  const activeSessionCanInterrupt = Boolean(
    connectorOnline &&
    interruptCapability?.supported &&
    interruptCapability.allowed &&
    (isWaiting || isRunning || isStopping || isWaitingApproval || isBlocked),
  )
  const showInterrupt = !creatingSession && canUseInterrupt && activeSessionCanInterrupt
  const draftSnapshotRef = React.useRef({ value, attachments })
  if (draftSnapshotRef.current.value !== value || draftSnapshotRef.current.attachments !== attachments) {
    draftRevisionRef.current += 1
    draftSnapshotRef.current = { value, attachments }
  }
  const attachmentIdentity = attachments.map((file) => file.id).join("\n")
  const previousAttachmentsRef = React.useRef(attachmentIdentity)
  React.useEffect(() => {
    if (previousAttachmentsRef.current === attachmentIdentity) return
    previousAttachmentsRef.current = attachmentIdentity
    // Editing the attachments is a new message, just like editing its text.
    onValueChange(valueRef.current)
  }, [attachmentIdentity, onValueChange])
  const [selectedPermissionMode, setSelectedPermissionMode] = React.useState("")
  const [selectedModel, setSelectedModel] = React.useState("")
  const [selectedReasoning, setSelectedReasoning] = React.useState("")
  const permissionItems = permissionCatalog?.permissions.map((item) => ({
    id: item.id,
    label: catalogI18nText(tNew, item.metadata, "labelKey", item.displayName),
    description: catalogI18nText(tNew, item.metadata, "descriptionKey", item.description),
    default: item.default,
    enabled: catalogItemEnabled(item),
    disabledReason: catalogItemDisabledReason(item),
    selectionId: item.selectionId,
  })) ?? []
  const modelItems = modelCatalog?.models.map((item) => ({
    id: item.id,
    label: modelCatalogDisplayName(
      item,
      modelCatalog.models,
      catalogI18nText(tNew, item.metadata, "labelKey", item.displayName),
      tNew("defaultReasoning"),
    ),
    default: item.default,
    enabled: catalogItemEnabled(item),
    disabledReason: catalogItemDisabledReason(item),
    selectionId: item.selectionId,
    reasoningItems: item.reasoningItems.map((reasoning) => ({
      id: reasoning.id,
      label: catalogI18nText(tNew, reasoning.metadata, "labelKey", reasoning.displayName),
      default: reasoning.default,
      enabled: catalogItemEnabled(reasoning),
      disabledReason: catalogItemDisabledReason(reasoning),
      selectionId: reasoning.selectionId,
    })),
  })) ?? []
  const selectedModelItem = modelItems.find((item) => item.id === selectedModel)
  const effortItems = selectedModelItem?.reasoningItems ?? []
  const modelSelectionValue = modelIdsForSelectionId(modelCatalog, runtimeSelections.model ?? null, dsh)
  const permissionSelectionValue = permissionIdForSelectionId(permissionCatalog, runtimeSelections.permission ?? null, dsh)
  const permissionValue = permissionSelectionValue
  const modelValue = modelSelectionValue?.modelId ?? ""
  const effortValue = modelSelectionValue?.reasoningId ?? ""
  const permissionLabel =
    permissionItems.find((item) => item.id === selectedPermissionMode)?.label ?? (dsh ? actualPermission?.name : null) ?? tNew("permissionMode")
  const modelLabel = selectedModelItem?.label ?? (dsh && actualModel?.model ? `${actualModel.model}（${actualModel.provider}）` : tNew("model"))
  const effortLabel = effortItems.find((item) => item.id === selectedReasoning)?.label ?? (dsh ? actualModel?.reasoningEffort : null) ?? tNew("reasoning")
  const hasSelectors = !openCode && Boolean(permissionItems.length > 0 || modelItems.length > 0)
  const compactSelectors = hasSelectors && composerWidth > 0 && composerWidth < 560
  const permissionSelectorDisabled = creatingSession || sourceUnavailable || !connectorOnline || !canUsePermissionCatalog
  const modelSelectorDisabled = creatingSession || sourceUnavailable || !connectorOnline || !canUseModelCatalog
  const effortSelectorDisabled = creatingSession || sourceUnavailable || !connectorOnline || !canUseEffortCatalog
  const selectorsDisabled = permissionSelectorDisabled && modelSelectorDisabled

  React.useEffect(() => {
    if (dsh) { setSelectedPermissionMode(permissionValue); return }
    const hasRuntimePermission = permissionItems.some((item) => item.id === permissionValue && item.enabled)
    const nextPermission = hasRuntimePermission
      ? permissionValue
      : permissionItems.find((item) => item.default && item.enabled)?.id
        ?? permissionItems.find((item) => item.enabled)?.id
        ?? ""
    setSelectedPermissionMode((current) =>
      hasRuntimePermission || !current || !permissionItems.some((item) => item.id === current && item.enabled)
        ? nextPermission
        : current,
    )
  }, [dsh, permissionItems, permissionValue])

  React.useEffect(() => {
    if (dsh) { setSelectedModel(modelValue); return }
    const hasRuntimeModel = modelItems.some((item) => item.id === modelValue && item.enabled)
    const nextModel = hasRuntimeModel
      ? modelValue
      : modelItems.find((item) => item.default && item.enabled)?.id
        ?? modelItems.find((item) => item.enabled)?.id
        ?? ""
    setSelectedModel((current) =>
      hasRuntimeModel || !current || !modelItems.some((item) => item.id === current && item.enabled) ? nextModel : current,
    )
  }, [dsh, modelItems, modelValue])

  React.useEffect(() => {
    if (dsh) { setSelectedReasoning(effortValue); return }
    const hasRuntimeEffort = effortItems.some((item) => item.id === effortValue && item.enabled)
    const nextEffort = hasRuntimeEffort
      ? effortValue
      : effortItems.find((item) => item.default && item.enabled)?.id
        ?? effortItems.find((item) => item.enabled)?.id
        ?? ""
    setSelectedReasoning((current) =>
      hasRuntimeEffort || !current || !effortItems.some((item) => item.id === current && item.enabled) ? nextEffort : current,
    )
  }, [dsh, effortItems, effortValue])
  const selectedModelSelection = selectionIdForModelCatalog(modelCatalog, selectedModel, selectedReasoning) ?? (dsh ? runtimeSelections.model : null)
  const selectedPermissionSelection = selectionIdForPermissionCatalog(permissionCatalog, selectedPermissionMode) ?? (dsh && actualPermission?.id !== 'custom' ? runtimeSelections.permission : null)
  const choosePermission = (permissionId: string) => {
    if (permissionId === selectedPermissionMode) return
    const previousPermission = selectedPermissionMode
    const nextSelection = selectionIdForPermissionCatalog(permissionCatalog, permissionId)
    if (!nextSelection) return
    setSelectedPermissionMode(permissionId)
    void onSelectionChange({ permission: nextSelection }).then((ok) => {
      if (!ok && !dsh) setSelectedPermissionMode(previousPermission)
    })
  }
  const chooseModel = (modelId: string, reasoningId: string) => {
    if (modelId === selectedModel && reasoningId === selectedReasoning) return
    const previousModel = selectedModel
    const previousReasoning = selectedReasoning
    const nextSelection = selectionIdForModelCatalog(modelCatalog, modelId, reasoningId)
    if (!nextSelection) return
    setSelectedModel(modelId)
    setSelectedReasoning(reasoningId)
    void onSelectionChange({ model: nextSelection }).then((ok) => {
      if (!ok && !dsh) {
        setSelectedModel(previousModel)
        setSelectedReasoning(previousReasoning)
      }
    })
  }
  const placeholder = creatingSession
    ? tSession("creatingPlaceholder")
    : isDisconnected || !connectorOnline
      ? tSession("deviceOfflinePlaceholder")
      : sourceUnavailable
        ? tSession("sourceUnavailablePlaceholder")
        : !session.takeover
          ? tSession("readOnlyPlaceholder")
      : pendingInteractionCount > 0
        ? tSession("waitingApprovalPlaceholder")
        : isWaiting
          ? tSession("pendingPlaceholder")
          : isRunning && canUseSteer
            ? tSession("steerPlaceholder")
          : isStopping || isRunning
            ? tSession("busyPlaceholder")
            : isWaitingApproval || isBlocked
              ? tSession("waitingApprovalPlaceholder")
              : isError
                ? tSession("errorPlaceholder")
                : tSession("replyPlaceholder")
  const nativeCommand = openCode && openCodeCommand(value)
  const unsupportedCommand = nativeCommand && (attachments.length > 0 || /[\r\n]/.test(value.trim()))
  const commandQuery = openCode && !nativeCommand ? null : commandQueryFromValue(value)
  const showCommandMenu = commandQuery !== null && attachments.length === 0
  const commandSuggestions = React.useMemo(
    () => runtimeCommands.filter((command) => commandMatchesQuery(command, commandQuery)),
    [commandQuery, runtimeCommands],
  )
  React.useEffect(() => {
    onCommandQueryChange(showCommandMenu ? commandQuery : null)
  }, [commandQuery, onCommandQueryChange, showCommandMenu])
  const command = commandFromValue(value, commandSuggestions, openCode)
  const canSubmitCommand = !unsupportedCommand && commandQuery !== null && attachments.length === 0 &&
    canRunCommand && (!openCode || command !== null)
  const canSubmitMessage =
    canSend && !unsupportedCommand &&
    (commandQuery === null || attachments.length > 0) &&
    session.takeover &&
    hasInput &&
    attachmentsReady &&
    (attachments.length === 0 || canUseAttachments)
  const concurrentWriter = runtimeState?.error?.code === "DSH_CONCURRENT_WRITER_DETECTED"
  const updateValue = React.useCallback((nextValue: string) => {
    draftRevisionRef.current += 1
    valueRef.current = nextValue
    onValueChange(nextValue)
  }, [onValueChange])

  const submit = async () => {
    if (!hasInput || submittingRef.current || unsupportedCommand) return
    if (commandQuery !== null && attachments.length === 0) {
      if (command && canRunCommand) {
        const parsed = parseCommandValue(value)
        const submittedRevision = draftRevisionRef.current
        if (!openCode) updateValue("")
        submittingRef.current = true
        try {
          const ok = await onCommand(command.id, { args: parsed.args, raw: parsed.raw })
          if (openCode && ok && mountedRef.current && draftRevisionRef.current === submittedRevision) updateValue("")
        } finally {
          submittingRef.current = false
        }
      }
      return
    }
    if (!canSubmitMessage || messageAction === null) return
    const text = value
    const files = attachments
    const submittedRevision = draftRevisionRef.current
    submittingRef.current = true
    try {
      const sent = await onSend(text, files, openCode ? {} : {
        ...(selectedModelSelection ? { model: selectedModelSelection } : {}),
        ...(selectedPermissionSelection ? { permission: selectedPermissionSelection } : {}),
      }, messageAction)
      if (sent && mountedRef.current) {
        const unchanged = draftRevisionRef.current === submittedRevision
        if (unchanged) updateValue("")
        // The parent may already have cleared an unchanged successful draft.
        if ((unchanged || valueRef.current === "") && draftSnapshotRef.current.attachments === files) {
          clear({ revokePreviews: false })
        }
      }
    } finally {
      submittingRef.current = false
    }
  }

  return (
    <div
      className="shrink-0 px-4 pb-4 pt-2"
      onDragEnter={onDragEnter}
      onDragLeave={onDragLeave}
      onDragOver={onDragOver}
      onDrop={onDrop}
    >
      <DragOverlay isDragging={isDragging} />
      <div className="mx-auto w-full max-w-3xl space-y-2">
        {unsupportedCommand ? <p role="alert" className="text-xs text-muted-foreground">{oc("commandUnavailable")}</p> : null}
        {openCode && Number(runtimeState?.metadata.inboxCount) > 0 ? (
          <p role="status" className="text-xs text-muted-foreground">{oc(isRunning ? "queued" : "pending")}</p>
        ) : null}
        {openCode && session.takeover && connectorOnline && !sourceUnavailable && !readingCapabilities && !creatingSession &&
          ((isWaitingApproval && (!capabilityIsUsable(effectiveCapabilities, CAPABILITY.approveInteraction, runtimeScope) ||
            pendingInteractionCount === 0)) ||
            (acceptsUserInput && (isRunning ? !canUseSteer || !canUseInterrupt : !canUseSendMessage))) ? (
          <div role="status" className="text-xs text-muted-foreground">
            {oc(isRunning ? "nativeOnly" : "readOnly")}{" "}
            <button type="button" className="underline" onClick={retryCapabilities}>{oc("refresh")}</button>
          </div>
        ) : null}
        {concurrentWriter ? (
          <div className="rounded-xl border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-700 dark:text-amber-300">
            {tSession("dshConcurrentWriter")}
          </div>
        ) : null}
        <div
          ref={composerRef}
          className={cn(
            "relative rounded-2xl border border-border bg-card/85 shadow-sm backdrop-blur-xl transition-colors supports-backdrop-filter:bg-card/70 focus-within:border-ring focus-within:ring-2 focus-within:ring-ring/20",
            isDragging && "border-primary bg-primary/5",
          )}
        >
          {isDragging ? (
            <div className="pointer-events-none absolute inset-0 z-10 flex items-center justify-center rounded-2xl bg-background/75 text-sm font-medium text-foreground backdrop-blur-sm">
              {tSession("dropFiles")}
            </div>
          ) : null}
          <div className="space-y-3 px-4 pt-4">
            <AttachmentPreviewList attachments={attachments} onRemove={remove} />
            {retryAction && messageAction === null ? (
              <p role="status" className="text-xs text-muted-foreground">{tSession("messageActionUnavailable")}</p>
            ) : null}
            {attachmentError ? <p role="alert" className="text-xs text-destructive">{attachmentError}</p> : null}
            {showCommandMenu ? (
              <div className="max-h-60 overflow-y-auto rounded-xl border border-border bg-popover p-1 text-sm shadow-sm">
                {openCode && !commandsLoading && commandQuery && !command && commandSuggestions.length > 0 ? (
                  <p role="status" className="px-3 py-1 text-xs text-muted-foreground">{oc("commandExact")}</p>
                ) : null}
                {commandsFailed ? (
                  <button type="button" className="w-full px-3 py-2 text-left text-sm hover:bg-accent" onClick={onReloadCommands}>
                    {tSession("commandReload")}
                  </button>
                ) : commandSuggestions.length > 0 ? (
                  commandSuggestions.map((command) => (
                    <button
                      key={command.id}
                      type="button"
                      className={cn(
                        "flex w-full items-start gap-3 rounded-lg px-3 py-2 text-left transition-colors hover:bg-accent hover:text-accent-foreground",
                        !command.enabled && "cursor-not-allowed opacity-50 hover:bg-transparent hover:text-current",
                      )}
                      disabled={!command.enabled || !canRunCommand}
                      onClick={() => {
                        if (!command.enabled || !canRunCommand) return
                        if (openCode) {
                          // Selecting a suggestion only fills in the command.
                          const args = value.trim().match(/^\/[^\s]+(\s+.*)$/)?.[1] ?? ""
                          const next = "/" + command.id + (args || (command.acceptsArgs ? " " : ""))
                          if (value.trim() !== next.trim()) updateValue(next)
                          composerRef.current?.querySelector("textarea")?.focus()
                          return
                        }
                        updateValue("")
                        void onCommand(command.id, { args: [], raw: `/${command.id}` })
                      }}
                    >
                      <span className="code-mono shrink-0 text-xs text-primary">/{command.id}</span>
                      <span className="min-w-0">
                        <span className="block font-medium">{command.title}</span>
                        <span className="block text-xs text-muted-foreground">
                          {command.disabledReason || command.description}
                        </span>
                      </span>
                    </button>
                  ))
                ) : commandsLoading ? (
                  <div className="px-3 py-2 text-xs text-muted-foreground">{tSession("commandLoading")}</div>
                ) : (
                  <div className="px-3 py-2 text-xs text-muted-foreground">{tSession("commandNoMatches")}</div>
                )}
              </div>
            ) : null}
            <Textarea
              value={value}
              onChange={(event) => updateValue(event.currentTarget.value)}
              onKeyDown={(event) => {
                if (event.nativeEvent.isComposing) return
                if (event.key === "Enter" && !event.shiftKey) {
                  event.preventDefault()
                  void submit()
                }
              }}
              placeholder={placeholder}
              disabled={!connectorOnline || isDisconnected || creatingSession || sourceUnavailable}
              className="min-h-12 max-h-40 resize-none overflow-y-auto rounded-none border-0 bg-transparent p-0 text-sm shadow-none focus-visible:ring-0 dark:bg-transparent"
            />
          </div>
          {/* No wrapping: the option controls shrink instead, so the takeover
              switch and send button always stay on the same row. */}
          <div className="flex items-center gap-1 px-3 pb-3 pt-2">
            <AttachmentButton
              attachments={attachments}
              onAttach={add}
              isDragging={isDragging}
              className="size-8"
              allowedMimeTypes={allowedMimeTypes}
              disabled={!canUseAttachments || isDisconnected || sourceUnavailable || creatingSession}
            />
            {openCode ? (
              <OpenCodePicker scope={{connectorId: session.connectorId, runtimeId: sessionRuntimeId(session), sessionId: session.id}}
                token={token} value={{agent: runtimeSelections.agent ?? undefined, model: runtimeSelections.model ?? undefined}}
                disabled={!acceptsUserInput || creatingSession || sending || selectionBusy || takeoverBusy || !canUseModelCatalog}
                onChange={(patch) => void onSelectionChange(patch)} />
            ) : null}
            {hasSelectors ? (
              compactSelectors ? (
                <SelectionSettingsDrawer
                  disabled={selectorsDisabled}
                  permissionDisabled={permissionSelectorDisabled}
                  modelDisabled={modelSelectorDisabled}
                  reasoningDisabled={effortSelectorDisabled}
                  buttonLabel={tNew("selectionSettings")}
                  title={tNew("selectionSettings")}
                  description={tNew("selectionSettingsDescription")}
                  permissionLabel={tNew("permissionMode")}
                  modelLabel={tNew("modelAndReasoning")}
                  reasoningLabel={tNew("reasoning")}
                  permissionItems={permissionItems}
                  selectedPermission={selectedPermissionMode}
                  onPermissionChange={choosePermission}
                  modelItems={modelItems}
                  selectedModel={selectedModel}
                  selectedReasoning={selectedReasoning}
                  onModelChange={chooseModel}
                />
              ) : (
                <>
                {permissionItems.length > 0 ? (
                  <DropdownMenu>
                    <DropdownMenuTrigger asChild>
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        className="h-8 min-w-0 shrink gap-1.5 rounded-xl px-2.5 text-muted-foreground"
                        disabled={permissionSelectorDisabled}
                      >
                        <span className="size-1.5 shrink-0 rounded-full bg-primary" />
                        <span className="min-w-0 truncate text-foreground">{permissionLabel}</span>
                        <ChevronDown className="size-3.5 opacity-60" />
                      </Button>
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="start" className="w-64">
                      {permissionItems.map((item) => (
                        <DropdownMenuItem
                          key={item.id}
                          disabled={!item.enabled}
                          className={cn(
                            "items-start gap-2 py-2.5",
                            selectedPermissionMode === item.id && "text-primary focus:text-primary",
                          )}
                          onSelect={() => choosePermission(item.id)}
                        >
                          <Check className={cn("mt-0.5 size-3.5", selectedPermissionMode === item.id ? "opacity-100" : "opacity-0")} />
                          <span className="min-w-0 flex-1">
                            <span className="block font-medium leading-none">{item.label}</span>
                            {(item.enabled ? item.description : item.disabledReason) ? (
                              <span className="mt-1 block whitespace-normal text-xs leading-snug text-muted-foreground">
                                {item.enabled ? item.description : item.disabledReason}
                              </span>
                            ) : null}
                          </span>
                        </DropdownMenuItem>
                      ))}
                    </DropdownMenuContent>
                  </DropdownMenu>
                ) : null}
                {modelItems.length > 0 ? (
                  <DropdownMenu>
                    <DropdownMenuTrigger asChild>
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        className="h-8 min-w-0 shrink gap-1.5 rounded-xl px-2.5 text-muted-foreground"
                        disabled={modelSelectorDisabled}
                      >
                        {effortItems.length > 0 ? <span className="text-foreground">{effortLabel}</span> : null}
                        {effortItems.length > 0 ? <span className="text-muted-foreground/50">·</span> : null}
                        <span className="min-w-0 max-w-40 truncate text-foreground">{modelLabel}</span>
                        <ChevronDown className="size-3.5 opacity-60" />
                      </Button>
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="start" className="w-56">
                      {modelItems.length > 0 ? (
                        modelItems.map((modelItem) => {
                          const modelEfforts = modelItem.reasoningItems
                          if (modelEfforts.length === 0) {
                            return (
                              <DropdownMenuItem
                                key={modelItem.id}
                                disabled={!modelItem.enabled}
                                className="gap-2"
                                onSelect={() => chooseModel(modelItem.id, "")}
                              >
                                <Check className={cn("size-3.5", selectedModel === modelItem.id ? "opacity-100" : "opacity-0")} />
                                <span className="min-w-0 flex-1">
                                  <span className="block truncate">{modelItem.label}</span>
                                  {!modelItem.enabled && modelItem.disabledReason ? (
                                    <span className="block truncate text-xs text-muted-foreground">
                                      {modelItem.disabledReason}
                                    </span>
                                  ) : null}
                                </span>
                              </DropdownMenuItem>
                            )
                          }
                          return (
                            <DropdownMenuSub key={modelItem.id}>
                              <DropdownMenuSubTrigger
                                className="gap-2"
                                disabled={effortSelectorDisabled || !modelItem.enabled}
                              >
                                <Check className={cn("size-3.5", selectedModel === modelItem.id ? "opacity-100" : "opacity-0")} />
                                <span className="max-w-40 truncate" title={modelItem.disabledReason ?? undefined}>
                                  {modelItem.label}
                                </span>
                              </DropdownMenuSubTrigger>
                              <DropdownMenuSubContent className="w-56">
                                {modelEfforts.map((item) => (
                                  <DropdownMenuItem
                                    key={item.id}
                                    disabled={!item.enabled}
                                    className="gap-2"
                                    onSelect={() => chooseModel(modelItem.id, item.id)}
                                  >
                                    <Check className={cn(
                                      "size-3.5",
                                      selectedModel === modelItem.id && selectedReasoning === item.id ? "opacity-100" : "opacity-0",
                                    )} />
                                    <span className="min-w-0 flex-1">
                                      <span className="block truncate">{item.label}</span>
                                      {!item.enabled && item.disabledReason ? (
                                        <span className="block truncate text-xs text-muted-foreground">
                                          {item.disabledReason}
                                        </span>
                                      ) : null}
                                    </span>
                                  </DropdownMenuItem>
                                ))}
                              </DropdownMenuSubContent>
                            </DropdownMenuSub>
                          )
                        })
                      ) : null}
                    </DropdownMenuContent>
                  </DropdownMenu>
                ) : null}
                </>
              )
            ) : null}
            <div
              role="switch"
              aria-checked={session.takeover}
              aria-disabled={!connectorOnline || takeoverBusy || creatingSession}
              tabIndex={connectorOnline && !takeoverBusy && !creatingSession ? 0 : -1}
              className={cn(
                "ml-auto flex h-8 shrink-0 items-center gap-2 rounded-xl px-2.5 text-sm text-muted-foreground transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2",
                connectorOnline && !takeoverBusy && !creatingSession && "cursor-pointer hover:bg-accent hover:text-accent-foreground",
                (!connectorOnline || takeoverBusy || creatingSession) && "opacity-50",
                session.takeover && "text-foreground",
              )}
              onClick={() => {
                if (!connectorOnline || takeoverBusy || creatingSession) return
                onToggleTakeover()
              }}
              onKeyDown={(event) => {
                if (!connectorOnline || takeoverBusy || creatingSession) return
                if (event.key === "Enter" || event.key === " ") {
                  event.preventDefault()
                  onToggleTakeover()
                }
              }}
            >
              {takeoverBusy ? (
                <Loader2 className="size-3.5 animate-spin" />
              ) : (
                <Switch
                  size="sm"
                  checked={session.takeover}
                  tabIndex={-1}
                  aria-hidden
                  className="pointer-events-none"
                />
              )}
              {tSession("takeover")}
            </div>
            <span className="mx-1 h-5 w-px shrink-0 bg-border" />
            {showInterrupt ? (
              <Button
                type="button"
                size="icon"
                variant="destructive"
                aria-label={tSession("interrupt")}
                className="size-8 rounded-full"
                disabled={interrupting || sending}
                onClick={onInterrupt}
              >
                {interrupting ? <Loader2 className="animate-spin" /> : <Square />}
              </Button>
            ) : null}
            <Button
              type="button"
              size="icon"
              aria-label={messageAction === "steer" ? tSession("steer") : tSession("send")}
              className="size-8 rounded-full"
              disabled={!(canSubmitCommand || canSubmitMessage)}
              onClick={() => { void submit() }}
            >
              {sending ? (
                <Loader2 className="animate-spin" />
              ) : (
                <ArrowUp />
              )}
            </Button>
          </div>
        </div>
      </div>
    </div>
  )
}

function commandQueryFromValue(value: string): string | null {
  const parsed = parseCommandValue(value)
  return parsed.command
}

function commandFromValue(value: string, suggestions: RuntimeCommand[], exactOnly = false): RuntimeCommand | null {
  const parsed = parseCommandValue(value)
  const query = parsed.command
  if (query === null) return null
  if (!query) return null
  const exact = suggestions.find((command) => command.id === query || command.aliases.includes(query))
  if (exactOnly) {
    if (!exact?.enabled || parsed.raw.slice(1).split(/\s+/, 1)[0] !== exact.id ||
      parsed.raw.length > 4096 || parsed.args.length > 32 || !commandAcceptsParsedArgs(exact, parsed.args)) return null
    return exact
  }
  if (exact && exact.enabled && (commandAcceptsParsedArgs(exact, parsed.args))) return exact
  if (parsed.args.length > 0) return null
  const onlyEnabled = suggestions.filter((command) => command.enabled)
  return onlyEnabled.length === 1 ? onlyEnabled[0] ?? null : null
}

function commandMatchesQuery(command: RuntimeCommand, query: string | null): boolean {
  if (query === null) return false
  const normalized = query.toLowerCase()
  if (!normalized) return true
  return (
    fuzzyIncludes(command.id.toLowerCase(), normalized) ||
    fuzzyIncludes(command.title.toLowerCase(), normalized) ||
    command.aliases.some((alias) => fuzzyIncludes(alias.toLowerCase(), normalized))
  )
}

function fuzzyIncludes(value: string, query: string): boolean {
  if (value.includes(query)) return true
  let index = 0
  for (const char of value) {
    if (char === query[index]) index += 1
    if (index === query.length) return true
  }
  return query.length === 0
}

function commandAcceptsParsedArgs(command: RuntimeCommand, args: string[]): boolean {
  return args.length === 0 || command.acceptsArgs
}

function parseCommandValue(value: string): { command: string | null; args: string[]; raw: string } {
  const raw = value.trim()
  if (!raw.startsWith("/") || raw.includes("\n")) return { command: null, args: [], raw }
  const parts = raw.slice(1).split(/\s+/).filter(Boolean)
  const command = parts[0]?.toLowerCase() ?? ""
  return {
    command,
    args: parts.slice(1),
    raw,
  }
}

function effectiveRuntimeStatus(
  runtimeState: SessionRuntimeState | null | undefined,
  session: SessionView,
): RuntimeStatusValue {
  if (runtimeState) return runtimeState.status
  return session.connectorStatus === "offline" ? "disconnected" : session.status
}
