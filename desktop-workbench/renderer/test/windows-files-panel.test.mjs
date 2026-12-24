import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { createRequire } from "node:module"
import test from "node:test"
import ts from "typescript"
import React, { act } from "react"
import { createRoot } from "react-dom/client"
import { JSDOM } from "jsdom"
import * as preview from "../src/components/session/session-file-preview-model.ts"

const require = createRequire(import.meta.url)
const h = React.createElement
const shell = new Proxy({}, { get: () => ({ children }) => h("div", null, children) })
const stubs = {
  "next-intl": { useTranslations: () => key => key },
  "./runtime-panel.css": {},
  "./file-type-icon": { FileTypeIcon: () => null },
  "./runtime-icons": shell,
  "@/lib/utils": { cn: (...args) => args.filter(Boolean).join(" ") },
  "@/lib/clipboard": {}, "@/lib/download": {}, "@/lib/file-preview-window": {},
  "@/hooks/use-compact-panel": { useCompactPanel: () => ({ compact: false }) },
  "@/components/discard-file-changes-dialog": { useDiscardFileChanges: () => ({}) },
  "@/components/workspace-context": { useWorkspace: () => ({}) },
  "@/components/session/session-file-preview-model": preview,
  "@/components/file-preview-page": {
    FilePathBreadcrumb: () => null,
    FilePreviewSurface: props => h("output", null, JSON.stringify(props)),
  },
}

function load(component) {
  const source = readFileSync(new URL("../src/components/panels/" + component + ".tsx", import.meta.url), "utf8")
  const js = ts.transpileModule(source, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  }).outputText
  const exports = {}
  new Function("exports", "require", js)(exports, name => name.startsWith("@/components/ui/") ? shell : stubs[name] ?? require(name))
  return exports
}

const cwd = "D:\\项目"
const file = "D:\\项目\\文档 100%20.md"
const directory = (name, path) => ({ name, path, type: "directory", size: null })
const entry = { name: "文档 100%20.md", path: file, type: "file", size: 9 }
const listing = {
  "": [directory("D:", "D:\\")],
  "D:\\": [directory("项目", cwd), directory("相邻", "D:\\相邻")],
  [cwd]: [entry, directory("循环", "d:/项目/")],
  "D:\\相邻": [],
}

async function panel(t, initialFile) {
  const { window } = new JSDOM("<div id='root'></div>", { pretendToBeVisual:true })
  window.HTMLElement.prototype.scrollIntoView = () => {}
  Object.assign(globalThis, { window, document: window.document, IS_REACT_ACT_ENVIRONMENT: true })
  const calls = []
  stubs["@/features/dashboard/api"] = { dashboardApi: {
    async connectorFsList(token, connectorId, { root, path }) {
      assert.equal(token, "test")
      assert.equal(connectorId, "remote")
      assert.equal(root, cwd)
      calls.push(path)
      if (path === "文档 100%20.md") return { result: { path:cwd, entries:[entry], targetType:"file", targetPath:file } }
      assert.ok(Object.hasOwn(listing, path), path)
      return { result: { path, entries:listing[path], targetType:"directory", targetPath:path } }
    },
  } }
  stubs["@/components/panels/lazy-file-tree"] = load("lazy-file-tree")
  const { FilesPanelBody } = load("files-panel")
  const root = createRoot(document.getElementById("root"))
  t.after(async () => {
    await act(async () => root.unmount())
    window.close()
    delete globalThis.window
    delete globalThis.document
    delete globalThis.IS_REACT_ACT_ENVIRONMENT
  })
  await act(async () => root.render(h(FilesPanelBody, {
    token:"test", connectorId:"remote", connectorDeviceOs:"windows", root:cwd, variant:"tab", initialFile,
  })))
  return calls
}

test("drive list expands the current project and its sibling, but never recurses into a real cycle", async t => {
  const calls = await panel(t)
  const row = title => document.querySelector('[role="treeitem"][title="' + title + '"]')
  await act(async () => row("D:").click())
  for (const title of ["项目", "相邻"]) {
    assert.equal(row(title).getAttribute("aria-disabled"), null)
    await act(async () => row(title).click())
    assert.equal(row(title).getAttribute("aria-expanded"), "true")
  }
  assert.equal(row("循环").getAttribute("aria-disabled"), "true")
  await act(async () => row("循环").click())
  assert.deepEqual(calls, ["", "D:\\", cwd, "D:\\相邻"])
  await act(async () => row(entry.name).click())
  assert.equal(JSON.parse(document.querySelector("output").textContent).initialPath, file)
})

test("file links use the canonical remote path and retain source line and column", async t => {
  const location = { lineNumber: 12, column: 4 }
  const calls = await panel(t, { source:"workspace", root:cwd, path:entry.name, name:entry.name, location })
  assert.deepEqual(calls, [entry.name])
  const props = JSON.parse(document.querySelector("output").textContent)
  assert.equal(props.initialPath, file)
  assert.equal(props.connectorId, "remote")
  assert.equal(props.root, cwd)
  assert.deepEqual(props.initialLocation, location)
})
