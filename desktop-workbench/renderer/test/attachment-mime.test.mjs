import assert from "node:assert/strict"
import test from "node:test"
import { attachmentMimeTypes, attachmentMimeAllowed, attachmentSizesAllowed } from "../src/components/session/capabilities.ts"

function capability(runtime, metadata = {}, supported = true) {
  return { capabilityId: "runtime.attachment", runtime, supported, available: true, allowed: true, metadata }
}

test("DSH MIME restrictions follow the selected runtime while older runtimes remain unrestricted", () => {
  const set = { revision: 1, capabilities: [capability("codex"), capability("dsh", {
    allowedMimeTypes: ["image/png", "image/jpeg", "image/webp", "image/gif"],
  })] }
  const allowed = attachmentMimeTypes(set, "dsh")
  for (const mime of ["image/png", "image/jpeg", "image/webp", "image/gif", "IMAGE/PNG"]) {
    assert.equal(attachmentMimeAllowed(mime, allowed), true)
  }
  for (const mime of ["application/pdf", "image/svg+xml", "image/avif", "application/octet-stream", ""]) {
    assert.equal(attachmentMimeAllowed(mime, allowed), false)
  }
  assert.equal(attachmentMimeAllowed("application/pdf", attachmentMimeTypes(set, "codex")), true)
  assert.equal(attachmentMimeAllowed("application/pdf", allowed), false, "already selected files are rejected after switching to DSH")
})

test("missing, disabled and malformed restrictions fail closed", () => {
  for (const set of [null, { revision: 1, capabilities: [capability("dsh", {}, false)] },
    { revision: 1, capabilities: [capability("dsh", { allowedMimeTypes: [] })] },
    { revision: 1, capabilities: [capability("dsh", { allowedMimeTypes: "image/*" })] }]) {
    assert.equal(attachmentMimeAllowed("image/png", attachmentMimeTypes(set, "dsh")), false)
  }
})

test("OpenCode budgets the complete attachment set before upload and after a runtime switch", () => {
  const mb = 1024 * 1024
  const accepted = attachmentMimeTypes({ revision: 4, capabilities: [capability("opencode", {
    allowedMimeTypes: ["text/plain", "image/png", "image/jpeg"], maxTotalBytes: mb,
  })] }, "opencode")
  assert.equal(attachmentMimeAllowed("text/plain; charset=utf-8", accepted), true)
  assert.equal(attachmentMimeAllowed("application/pdf", accepted), false)
  assert.equal(attachmentSizesAllowed([{ size: mb - 1 }, { size: 1 }], mb), true)
  assert.equal(attachmentSizesAllowed([{ size: mb }, { size: 1 }], mb), false)
  assert.equal(attachmentSizesAllowed([{ size: 0 }], mb), false)
  assert.equal(attachmentSizesAllowed([{ size: mb + 1 }]), true)
})
