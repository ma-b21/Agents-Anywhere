import type { DeviceRuntimeView, SessionRuntimeState } from "@/features/dashboard/types"

export type AgentDecision = "new" | "continue"

export function sourceChallenge(runtime: Pick<DeviceRuntimeView, "runtimeType" | "error">) {
  const error = runtime.error
  if (runtime.runtimeType !== "opencode" || typeof error?.message !== "string") return null
  const match = /^OpenCode source is quarantined; verify the source before importing; set sourceDecision=(new|continue\/new) and sourceConfirmation=([a-f0-9]{64}) in runtime configuration$/.exec(error.message)
  return match?.[1] && match[2]
    ? { choices: match[1].split("/") as AgentDecision[], confirmation: match[2] }
    : null
}

export type OpenCodeScope = {
  connectorId: string
  runtimeId: string
  sessionId?: string
  cwd?: string
}

// Multi-segment absolute paths are messages even when they start a line.
export function openCodeCommand(value: string) {
  const text = value.trimStart()
  return text.startsWith("/") && !/^\/[^\s/]*\//.test(text)
}

export function nativeSelectionState(
  current: SessionRuntimeState | null | undefined,
  observed: SessionRuntimeState | null | undefined,
  sessionId: string,
  runtimeId: string,
) {
  if (!observed || observed.sessionId !== sessionId || observed.runtime !== "opencode" ||
    (observed.runtimeId ?? observed.runtime) !== runtimeId || !Number.isSafeInteger(observed.updatedSeq) ||
    (current && observed.updatedSeq < current.updatedSeq)) return current
  return observed
}

export type OpenCodeChoices = { agent?: string; model?: string }
export type OpenCodeOption = { selectionId: string; displayName: string }

export function projectKey(scope: OpenCodeScope) {
  return JSON.stringify([scope.connectorId, scope.runtimeId, scope.sessionId, scope.cwd])
}

export function matchesCatalog(scope: OpenCodeScope, value: {
  runtime: string
  runtimeId?: unknown
  context?: { cwd?: string | null; sessionId?: string | null } | null
}) {
  return value.runtime === "opencode" && value.runtimeId === scope.runtimeId &&
    (scope.sessionId
      ? value.context?.sessionId === scope.sessionId
      : Boolean(scope.cwd) && !value.context?.sessionId && value.context?.cwd === scope.cwd)
}

export function modelName(selection?: string | null) {
  if (!selection?.startsWith("opencode-model:")) return ""
  try {
    const parts: unknown = JSON.parse(selection.slice("opencode-model:".length))
    if (Array.isArray(parts) && parts.length === 3 && parts.every((part) => part === null || typeof part === "string")) {
      return [parts[1], parts[2]].filter(Boolean).join(" · ")
    }
  } catch {}
  return ""
}

export function createOutcome(result: unknown): "accepted" | "rejected" | "unknown" {
  if (!result || typeof result !== "object") return "unknown"
  const ack = result as Record<string, unknown>
  // Successful runtime operations omit the optional ok flag.
  if (ack.deliveryStatus === "rejected") return "rejected"
  return ack.ok !== false && ack.created === true && ack.accepted === true &&
    ack.deliveryStatus === "accepted" ? "accepted" : "unknown"
}
