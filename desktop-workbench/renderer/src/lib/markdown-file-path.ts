import { filePreviewLocation, type FilePreviewLocation } from "./file-preview-location.ts"

type FileTarget = { path: string; location?: FilePreviewLocation }

function decodePath(value: string) {
  // Keep literal percent signs and malformed escapes without decoding twice.
  return value.replace(/(?:%[a-f0-9]{2})+/gi, (part) => {
    try {
      return decodeURIComponent(part)
    } catch {
      return part
    }
  })
}

/** A link is a URL, but an inline code span is a literal filesystem path. */
export function markdownFileTarget(value: string, inline = false): FileTarget | null {
  if (!value || value !== value.trim() || /^[#?]/.test(value)) return null
  const hashLocation = /#L(\d+)(?:C(\d+))?(?:-L?\d+(?:C\d+)?)?$/i.exec(value)
  let path = hashLocation ? value.slice(0, hashLocation.index) : value
  if (!inline) path = decodePath(path)
  if (!path || /[\u0000-\u001f\u007f]/.test(path)) return null
  if (/^file:/i.test(path)) {
    // Never turn a file://host URL into a network share request.
    if (!/^file:(?:\/\/(?:localhost)?)?\/(?![\\/])/i.test(path)) return null
    path = path.replace(/^file:(?:\/\/(?:localhost)?)?/i, "")
  }
  path = path.replace(/^\/([A-Za-z]:[\\/])/, "$1")
  if (/^[a-z][a-z0-9+.-]*:/i.test(path) && !/^[a-z]:[\\/]/i.test(path) &&
      !/^[^:]+\.[a-z0-9]+:\d+(?::\d+)?$/i.test(path)) return null
  const colonLocation = !hashLocation ? /:(\d+)(?::(\d+))?$/.exec(path) : null
  if (colonLocation) path = path.slice(0, colonLocation.index)
  if (!path.trim() || /^[\\/]{2}/.test(path)) return null
  if (inline && (!/[\\/]/.test(path) || !/\.[a-z0-9]+$/i.test(path) ||
      (path.includes(" ") && !/^(?:[A-Za-z]:|\.{1,2}|~)?[\\/]/.test(path)))) return null
  const suffix = hashLocation ?? colonLocation
  const location = filePreviewLocation(suffix?.[1] ?? null, suffix?.[2] ?? null)
  return location ? { path, location } : { path }
}

export function markdownHrefToFilePath(href: string): string | null {
  return markdownFileTarget(href)?.path ?? null
}
