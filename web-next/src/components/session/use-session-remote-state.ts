"use client"

import * as React from "react"
import { createSessionRemoteStore, type SessionRemoteUpdate } from "./session-remote-store"

/** Initializers must be pure: React may retry/discard initialization renders.
 * Unlike useState, business updaters commit synchronously, outside rendering;
 * external-store writes are not promised to be nonblocking transitions.
 */
export function useSessionRemoteState<T>(sessionKey: string, initial: () => T): [T, (action: SessionRemoteUpdate<T>) => void] {
  const [owner, setOwner] = React.useState(() => ({ sessionKey, store: createSessionRemoteStore(initial()) }))
  let currentOwner = owner
  if (owner.sessionKey !== sessionKey) {
    // Adjust this hook's owner during render, without changing the old store.
    // A delayed callback retains only its old session's setter/store.
    currentOwner = { sessionKey, store: createSessionRemoteStore(initial()) }
    setOwner(currentOwner)
  }
  const { store } = currentOwner
  const value = React.useSyncExternalStore(store.subscribe, store.getSnapshot, store.getSnapshot)
  return [value, store.update]
}
