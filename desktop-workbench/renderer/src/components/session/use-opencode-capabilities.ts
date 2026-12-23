"use client"

import * as React from "react"
import { dashboardApi } from "@/features/dashboard/api"
import type { ProtocolCapabilitySet } from "@/features/dashboard/types"

export function confirmedOpenCodeActions(
  capabilitySet: ProtocolCapabilitySet, sessionId: string, runtimeId: string | null, status: string,
) {
  if (!runtimeId || capabilitySet.capabilities.some((cap) =>
    cap.scope !== "session" || cap.runtime !== "opencode" || cap.sessionId !== sessionId || cap.runtimeId !== runtimeId)) return false
  const expected = status === "running" ? ["session.steer", "session.interrupt"]
    : status === "waiting_approval" ? ["session.interaction.approval"] : ["session.send_message"]
  return expected.every((id) => capabilitySet.capabilities.some((cap) =>
    cap.available && cap.allowed && cap.supported && cap.capabilityId === id))
}

// Session actions depend on live ownership and native process state. Persisted
// capability snapshots may be from the preceding turn or a previous owner.
export function useOpenCodeCapabilities(
  token: string, sessionId: string, runtimeId: string | null, status: string,
  enabled: boolean, processActive: boolean,
) {
  const [revision, retry] = React.useReducer((n: number) => n + 1, 0)
  const key = JSON.stringify([sessionId, runtimeId, status, enabled, processActive, revision])
  const [live, setLive] = React.useState<{key: string; caps: ProtocolCapabilitySet | null} | null>(null)

  React.useEffect(() => {
    if (!enabled) {
      setLive(null)
      return
    }
    let generation = 0
    let timer: number | undefined
    const read = () => {
      window.clearTimeout(timer)
      const owner = ++generation
      setLive(null)
      if (document.visibilityState === "hidden") return
      const request = async (attempt: number) => {
        try {
          const { capabilitySet } = await dashboardApi.getSessionRuntimeCapabilities(token, sessionId)
          if (owner !== generation) return
          if (!confirmedOpenCodeActions(capabilitySet, sessionId, runtimeId, status)) {
            if (attempt < 2) timer = window.setTimeout(() => void request(attempt + 1), 400 * (attempt + 1))
            else setLive({ key, caps: null })
            return
          }
          setLive({ key, caps: capabilitySet })
        } catch {
          if (owner !== generation) return
          if (attempt < 2) timer = window.setTimeout(() => void request(attempt + 1), 500 * (attempt + 1))
          else setLive({ key, caps: null })
        }
      }
      void request(0)
    }
    read()
    window.addEventListener("focus", read)
    document.addEventListener("visibilitychange", read)
    return () => {
      generation++
      window.clearTimeout(timer)
      window.removeEventListener("focus", read)
      document.removeEventListener("visibilitychange", read)
    }
  }, [token, key, enabled, sessionId, runtimeId, status])

  return { caps: live?.key === key ? live.caps : null, loading: enabled && live?.key !== key, retry }
}
