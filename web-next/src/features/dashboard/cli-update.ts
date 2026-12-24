export type CliUpdate = {
  state: "off" | "current" | "unavailable" | "available" | "installing" | "failed" | "ready"
  currentVersion?: string
  version?: string
}

type Offer = CliUpdate & {
  state: "available" | "installing" | "failed" | "ready"
  currentVersion: string
  version: string
}

const stable = /^(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}$/

export function cliOffer(value: CliUpdate): Offer | null {
  if (["available", "installing", "failed", "ready"].includes(value.state)
    && stable.test(value.version ?? "") && stable.test(value.currentVersion ?? "")) {
    return value as Offer
  }
  return null
}

// Polls only read status. Installing requires the exact offer already shown to the user.
export function watchCliUpdate(
  query: (version?: string) => Promise<CliUpdate>,
  render: (offer: Offer | null) => void,
  onFailure: () => void,
  schedule = (fn: () => void, ms: number) => {
    const timer = setTimeout(fn, ms)
    return () => clearTimeout(timer)
  },
) {
  let revision = 0
  let offer: Offer | null = null
  let cancel = () => {}
  let stopped = false
  let first = true

  const check = async (approval?: string) => {
    const ticket = ++revision
    cancel()
    let delay = 30 * 60_000
    try {
      const status = await query(approval)
      if (stopped || revision !== ticket) return
      offer = cliOffer(status)
      render(offer)
      if (status.state === "off") return
      if (status.state === "installing") delay = 3_000
      if (status.state === "unavailable" && first) delay = 20_000
    } catch {
      if (stopped || revision !== ticket) return
      // Older servers may not implement the status route. Keep chat usable.
      if (approval || offer?.state === "installing") {
        onFailure()
        render(null)
        offer = null
        delay = 10_000
      }
    }
    first = false
    cancel = schedule(() => { void check() }, delay)
  }

  void check()
  return {
    install(version: string) {
      if (stopped || !offer || offer.version !== version || !["available", "failed"].includes(offer.state)) return
      offer = { ...offer, state: "installing" }
      render(offer)
      void check(version)
    },
    stop() { stopped = true; cancel() },
  }
}
