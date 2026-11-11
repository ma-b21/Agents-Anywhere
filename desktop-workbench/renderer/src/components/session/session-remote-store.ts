export type SessionRemoteUpdate<T> = T | ((current: T) => T)

/** Component-local synchronous owner, not a history cache or network service.
 * Callers must treat published values as immutable. Rollback covers only the
 * stored reference, never mutations/side effects performed by a callback.
 */
export function createSessionRemoteStore<T>(initial: T) {
  let current = initial
  let computing = false
  let notifying = false
  let changedDuringNotification = false
  const listeners = new Set<() => void>()

  const getSnapshot = (): T => current // No clock/gate reads or allocations.
  const subscribe = (listener: () => void): (() => void) => {
    // Each registration owns its cleanup, even for the same function twice.
    const registration = () => listener()
    listeners.add(registration)
    return () => { listeners.delete(registration) }
  }

  const update = (action: SessionRemoteUpdate<T>): void => {
    if (computing) throw new Error("Session state updater cannot recursively write")
    let next: T
    computing = true
    try {
      next = typeof action === "function" ? (action as (value: T) => T)(current) : action
    } finally {
      computing = false
    }
    if (Object.is(next, current)) return
    current = next
    changedDuringNotification = true
    if (notifying) return // Reentrant listener writes commit once, without recursion.

    notifying = true
    const errors: unknown[] = []
    try {
      let rounds = 0
      do {
        changedDuringNotification = false
        for (const listener of [...listeners]) {
          if (!listeners.has(listener)) continue
          try { listener() } catch (error) { errors.push(error) }
        }
        rounds += 1
        if (changedDuringNotification && rounds >= 64) {
          errors.push(new Error("Session state notification cycle exceeded its bound"))
          break
        }
      } while (changedDuringNotification)
    } finally {
      notifying = false
      changedDuringNotification = false
    }
    // Notification failure is after commit, not a failed/rolled-back updater.
    if (errors.length) throw new AggregateError(errors, "Session state notification failed")
  }

  return Object.freeze({ getSnapshot, subscribe, update })
}
