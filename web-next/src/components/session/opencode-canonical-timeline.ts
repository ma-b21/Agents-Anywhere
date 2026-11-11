import type { TimelineItem } from "@/features/dashboard/types"

/** The reserved preview namespace is transport evidence, never canonical text.
 * Do not apply at the API/WS boundary: the live owner must first observe the
 * original input's version/sequence in the same commit as canonical merging.
 * Retain server contentHash/revision/updatedSeq as wire-version facts; that
 * hash is NOT a locally calculated digest of the sanitized content.
 */
export function canonicalTimelineItem(item: TimelineItem): TimelineItem {
  if (!Object.hasOwn(item.content, "opencodeProjection")) return item
  const projection = item.content.opencodeProjection
  const isRecord = projection !== null && typeof projection === "object" && !Array.isArray(projection)
  if (isRecord && !Object.hasOwn(projection, "livePreview")) return item

  const content = { ...item.content }
  if (isRecord) {
    const flags = { ...projection } as Record<string, unknown>
    delete flags.livePreview
    content.opencodeProjection = flags
  } else {
    // Malformed values in the reserved namespace may also contain a body.
    delete content.opencodeProjection
  }
  return { ...item, content }
}

/** Copy only changed paths, retaining the original list for a canonical noop. */
export function canonicalTimelineItems(items: TimelineItem[]): TimelineItem[] {
  let result: TimelineItem[] | null = null
  for (const [index, current] of items.entries()) {
    const item = canonicalTimelineItem(current)
    if (item !== current) result ??= items.slice()
    if (result) result[index] = item
  }
  return result ?? items
}
