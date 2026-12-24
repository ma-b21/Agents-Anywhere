import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { createRequire } from "node:module"
import test from "node:test"
import vm from "node:vm"
import React, { act } from "react"
import { createRoot } from "react-dom/client"
import { renderToStaticMarkup } from "react-dom/server"
import { JSDOM } from "jsdom"
import ts from "typescript"
import { remarkStandaloneDisplayMath } from "../src/lib/markdown-math.ts"
import { markdownFileTarget } from "../src/lib/markdown-file-path.ts"

const require = createRequire(import.meta.url)
const passthrough = ({ children }) => React.createElement("div", null, children)
const stubs = {
  "@/components/mermaid-preview": { MermaidPreview: ({ code, children }) => React.createElement("div", { "data-mermaid-source": code }, children) },
  "@/lib/markdown-math": { remarkStandaloneDisplayMath },
  "@/lib/clipboard": { copyText() {} },
  "@/lib/utils": { cn: (...args) => args.filter(Boolean).join(" ") },
  "@/lib/code-highlight": { highlightCode: code => code },
  "@/lib/file-preview-window": { openNativeFilePreviewWindow() {} },
  "@/lib/markdown-file-path": { markdownFileTarget },
  "@/components/ui/badge": { Badge: passthrough },
  "@/components/ui/scroll-area": { ScrollArea: passthrough, ScrollBar: () => null },
  "@/components/session/session-file-preview-context": { useSessionFilePreviewOpener: () => null },
  "next-intl": { useTranslations: () => key => key },
}
const source = ts.transpileModule(readFileSync(new URL("../src/components/markdown-text.tsx", import.meta.url), "utf8"), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true },
}).outputText
const context = vm.createContext({ exports: {}, require: name => stubs[name] ?? require(name) })
vm.runInContext(source, context)
function render(text) {
  return new JSDOM(renderToStaticMarkup(React.createElement(context.exports.MarkdownText, { text }))).window.document
}

test("renders Fourier equations as display math, including same-line dollar delimiters", () => {
  const formula = String.raw`F(\omega)=\int_{-\infty}^{\infty} f(t)e^{-i\omega t}\,dt`
  for (const text of [`$$${formula}$$`, `$$\n${formula}\n$$`]) {
    const doc = render(text)
    assert.equal(doc.querySelectorAll(".katex-display").length, 1)
    assert.equal(doc.querySelector("annotation").textContent, formula)
    assert.equal(doc.querySelector(".katex-error"), null)
    assert.equal(doc.querySelector("pre"), null)
  }
})

test("real Markdown drive links use the active session preview, never a second app window", async t => {
  const { window } = new JSDOM('<div id="root"></div>', { url:"https://fixture.invalid/" })
  const previous = { window: globalThis.window, document: globalThis.document, act: globalThis.IS_REACT_ACT_ENVIRONMENT }
  globalThis.window = window
  globalThis.document = window.document
  globalThis.IS_REACT_ACT_ENVIRONMENT = true
  const root = createRoot(window.document.getElementById("root"))
  const provider = stubs["@/components/session/session-file-preview-context"]
  const native = stubs["@/lib/file-preview-window"]
  const targets = []
  const old = provider.useSessionFilePreviewOpener
  const oldOpen = native.openNativeFilePreviewWindow
  native.openNativeFilePreviewWindow = () => assert.fail("opened a second window")
  provider.useSessionFilePreviewOpener = () => target => targets.push({ ...target })
  t.after(async () => {
    await act(() => root.unmount())
    globalThis.window = previous.window
    globalThis.document = previous.document
    globalThis.IS_REACT_ACT_ENVIRONMENT = previous.act
    provider.useSessionFilePreviewOpener = old
    native.openNativeFilePreviewWindow = oldOpen
    window.close()
  })
  const session = { id: "remote", connectorId: "c", cwd: "D:\\THSS" }
  const text = [
    "已重新梳理 [CL-C1技术方案.md](D:/THSS/数据采集与协议解析/CL-C1技术方案.md)。",
    "[带空格](D:/THSS/中文 资料/进度 100%.md)",
    "[带括号](C:/Program Files (x86)/工具/说明.md)",
    "[文件](file:///D:/THSS/%E4%B8%AD%20A.md#L12C2)",
    "[相对](../abc/文档%2520A.md:42)",
    "[反斜杠](D:\\THSS\\文件.md)",
    "[角括号](<D:/THSS/文 件.md>)",
    "[外部](https://example.org/1)",
    "[src/test.ts](https://example.org/2)",
    "[bad](javascript:alert(1)) [分享](file://other/share/file.md) [空]() [锚点](#inner)",
    "[\x60D:/foo.md\x60](D:/bar.md)",
    "\x60D:\\THSS\\文件 1.txt:20\x60",
  ].join("\n\n")
  await act(() => root.render(React.createElement(context.exports.MarkdownText, { text, session, token: "stub" })))
  const doc = window.document
  assert.deepEqual(Array.from(doc.querySelectorAll("a"), a => a.getAttribute("href")), ["https://example.org/1", "https://example.org/2"])
  assert.equal(doc.querySelectorAll("button button").length, 0)
  for (const button of doc.querySelectorAll("button")) await act(() => button.click())
  assert.deepEqual(targets.map(t => t.path), [
    "D:/THSS/数据采集与协议解析/CL-C1技术方案.md",
    "D:/THSS/中文 资料/进度 100%.md", "C:/Program Files (x86)/工具/说明.md", "D:/THSS/中 A.md", "../abc/文档%20A.md",
    "D:\\THSS\\文件.md", "D:/THSS/文 件.md", "D:/bar.md", "D:\\THSS\\文件 1.txt",
  ])
  assert.ok(targets.every(t => t.source === "workspace" && t.root === session.cwd))
  assert.equal(targets[0].name, "CL-C1技术方案.md")
  assert.deepEqual(targets[3].location, { lineNumber:12, column:2 })
  assert.deepEqual(targets[4].location, { lineNumber:42, column:1 })
  assert.deepEqual(targets.at(-1).location, { lineNumber:20, column:1 })
  provider.useSessionFilePreviewOpener = () => null
  await act(() => root.render(React.createElement(context.exports.MarkdownText, { text, session, token:"test" })))
  assert.equal(doc.querySelectorAll("button").length, 0)
  assert.equal(doc.querySelectorAll("a").length, 2)
  await act(() => root.render(React.createElement(context.exports.MarkdownText, { text })))
  assert.equal(doc.querySelectorAll("button").length, 0)
  assert.equal(doc.querySelectorAll("a").length, 2)
})

test("inline math stays inline inside Chinese prose", () => {
  const doc = render(String.raw`以频率 $f$ 表示（$\omega = 2\pi f$）。`)
  assert.equal(doc.querySelectorAll(".katex").length, 2)
  assert.equal(doc.querySelector(".katex-display"), null)
  assert.match(doc.body.textContent, /以频率/)
})

test("code and escaped dollars remain literal", () => {
  const doc = render('`$x$`\n\n```text\n$$x^2$$\n```\n\n价格 \\$5')
  assert.equal(doc.querySelector(".katex"), null)
  assert.match(doc.querySelector("pre").textContent, /\$\$x\^2\$\$/)
  assert.match(doc.body.textContent, /价格 \$5/)
})

test("incomplete streaming math and invalid LaTeX do not crash the reply", () => {
  assert.match(render('before $x^').body.textContent, /before \$x\^/)
  assert.match(render(String.raw`before $\frac{$ after`).body.textContent, /after/)
})

test("GFM tables and normal highlighted code blocks remain available", () => {
  const doc = render('| A | B |\n| - | - |\n| 1 | 2 |\n\n```js\nconst n = 1\n```')
  assert.equal(doc.querySelectorAll("td").length, 2)
  assert.match(doc.querySelector("pre").textContent, /const n = 1/)
})


test("Mermaid fences route to the diagram renderer while preserving source", () => {
  const doc = render('```mermaid\ngraph LR; A-->B\n```\n\n```text\ngraph LR; A-->B\n```')
  assert.equal(doc.querySelectorAll("[data-mermaid-source]").length, 1)
  assert.equal(doc.querySelector("[data-mermaid-source]").getAttribute("data-mermaid-source"), "graph LR; A-->B")
  assert.equal(doc.querySelectorAll("pre").length, 2)
})


test("streaming Markdown preserves the mounted Mermaid subtree", async () => {
  const { window } = new JSDOM('<div id="root"></div>')
  const previous = { window: globalThis.window, document: globalThis.document, act: globalThis.IS_REACT_ACT_ENVIRONMENT }
  globalThis.window = window
  globalThis.document = window.document
  globalThis.IS_REACT_ACT_ENVIRONMENT = true
  const root = createRoot(window.document.getElementById("root"))
  const renderMessage = async text => act(() => root.render(React.createElement(context.exports.MarkdownText, { text })))
  try {
    await renderMessage('```mermaid\ngraph LR; A-->B\n```')
    const diagram = window.document.querySelector('[data-mermaid-source]')
    assert.ok(diagram)
    await renderMessage('```mermaid\ngraph LR; A-->B\n```\n\n继续回复')
    assert.equal(window.document.querySelector('[data-mermaid-source]'), diagram)
    await renderMessage('```mermaid\ngraph LR; A-->B; B-->C\n```\n\n继续回复')
    assert.equal(window.document.querySelector('[data-mermaid-source]'), diagram)
    assert.equal(diagram.getAttribute('data-mermaid-source'), 'graph LR; A-->B; B-->C')
  } finally {
    await act(() => root.unmount())
    globalThis.window = previous.window
    globalThis.document = previous.document
    globalThis.IS_REACT_ACT_ENVIRONMENT = previous.act
    window.close()
  }
})
