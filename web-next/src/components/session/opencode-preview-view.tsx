"use client"

import * as React from "react"
import { useTranslations } from "next-intl"

import { Marker, MarkerContent } from "@/components/ui/marker"
import { TimelineEntry } from "./session-timeline-entry"
import type { SessionView, TimelineItem } from "@/features/dashboard/types"
import { sessionRuntimeId, sessionRuntimeType } from "@/features/dashboard/runtime-instances"
import type { OpenCodePreviewOverlay } from "./opencode-live-preview"
import type { OpenCodePreviewView } from "./opencode-preview-owner"

const PreviewContext = React.createContext<OpenCodePreviewView | null>(null)
export const OpenCodePreviewProvider = PreviewContext.Provider

function previewRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : null
}

/** Cached metadata only; no gate/clock/sanitation side effects during render. */
export function selectOpenCodePreview(
  view: OpenCodePreviewView | null,
  session: SessionView,
  item: TimelineItem,
  readOnly: boolean,
): OpenCodePreviewOverlay | null {
  const source = previewRecord(item.source)
  const content = previewRecord(item.content)
  if (readOnly || !view || session.id !== view.scope.sessionId || item.sessionId !== session.id ||
      sessionRuntimeType(session) !== "opencode" || sessionRuntimeId(session) !== view.scope.runtimeId ||
      source?.runtime !== "opencode" || source.runtimeId !== view.scope.runtimeId || item.role !== "assistant") return null
  const flags = previewRecord(content?.opencodeProjection)
  if (!flags ||
      flags.version !== 1 || flags.sourceGeneration !== view.scope.sourceGeneration || flags.hidden !== false || flags.partial !== false ||
      !((item.type === "message" && source.itemType === "text" && content?.kind === "markdown") ||
        (item.type === "system" && source.itemType === "reasoning" && content?.kind === "reasoning"))) return null
  return view.overlays.find(overlay => overlay.partId === item.id) ?? null
}

export function OpenCodeTemporaryPreview({ session, item, readOnly = false }: {
  session: SessionView
  item: TimelineItem
  readOnly?: boolean
}) {
  const view = React.useContext(PreviewContext)
  const tSession = useTranslations("dashboard.session")
  const overlay = selectOpenCodePreview(view, session, item, readOnly)
  if (!overlay) return null
  const label = tSession("opencodeTemporaryPreview")
  return (
    <section aria-label={label} data-slot="opencode-temporary-preview" className="min-w-0 max-w-full">
      <Marker>
        <MarkerContent>{label}</MarkerContent>
      </Marker>
      <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-words text-sm text-muted-foreground">{overlay.text}</pre>
    </section>
  )
}

/** The provisional surface is a sibling, never inside the canonical card or
 * its copy menu. Do not pass overlay text through TimelineItem/content props.
 */
export function OpenCodeTimelineEntry(props: React.ComponentProps<typeof TimelineEntry>) {
  return (
    <>
      <TimelineEntry {...props} />
      <OpenCodeTemporaryPreview session={props.session} item={props.item} readOnly={props.readOnly} />
    </>
  )
}
