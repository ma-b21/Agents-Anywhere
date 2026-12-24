import assert from "node:assert/strict"
import test from "node:test"

import { markdownFileTarget, markdownHrefToFilePath } from "../src/lib/markdown-file-path.ts"

test("Markdown file links decode Unicode paths before Connector preview", () => {
  assert.equal(
    markdownHrefToFilePath("D:/%E4%B8%AD%E6%96%87/%E6%96%87%E4%BB%B6.md:12"),
    "D:/中文/文件.md",
  )
  assert.equal(markdownHrefToFilePath("%E7%AC%94%E8%AE%B0%20A.md"), "笔记 A.md")
})

test("Markdown file links decode once and tolerate literal percent signs", () => {
  assert.equal(markdownHrefToFilePath("report%2520final.md"), "report%20final.md")
  assert.equal(markdownHrefToFilePath("report%final.md"), "report%final.md")
  assert.equal(markdownHrefToFilePath("D:/中文/进度 100%.md:3:2"), "D:/中文/进度 100%.md")
})

test("drive links, file URIs, relative paths and source locations round trip exactly once", () => {
  assert.deepEqual(markdownFileTarget("D:/数据/100%25%20%E4%B8%AD.md#L12C5"), {
    path: "D:/数据/100% 中.md", location: { lineNumber: 12, column: 5 },
  })
  assert.deepEqual(markdownFileTarget("file:///C:/A%20B/a.txt:9:3"), {
    path: "C:/A B/a.txt", location: { lineNumber: 9, column: 3 },
  })
  assert.deepEqual(markdownFileTarget("file://localhost/D:/src/a.ts#L33-L48"), {
    path: "D:/src/a.ts", location: { lineNumber: 33, column: 1 },
  })
  assert.equal(markdownHrefToFilePath("file:///home/甲/100%2520.md"), "/home/甲/100%20.md")
  assert.equal(markdownHrefToFilePath("example.ts:123:9"), "example.ts")
  assert.equal(markdownHrefToFilePath("/D:/中文/文件.md"), "D:/中文/文件.md")
  assert.equal(markdownHrefToFilePath("D:%5C%E6%96%87%5Ca.md"), "D:\\文\\a.md")
  assert.equal(markdownHrefToFilePath("../文%20件%23L12"), "../文 件#L12")
  assert.equal(markdownFileTarget("D:\\文 档\\100%20.md", true).path, "D:\\文 档\\100%20.md")
  assert.equal(markdownFileTarget("try src/app.ts", true), null)
  assert.equal(markdownHrefToFilePath("D:/100%未完成/%E6%96%87.txt"), "D:/100%未完成/文.txt")
})

test("non-local URLs, non-file schemes, shares and unsafe input do not become file links", () => {
  for (const link of ["", "#anchor", "https://example.com/dir/a.md", "mailto:user@test.test", "data:text/plain,x",
      "javascript:1", "javascript:alert(1)", "file://other/share/path", "//host/doc.md", "%5C%5Chost%5Cdoc.md",
      "file:////host/doc", "D:/a%00b", "app://workbench/", "D:relative"]) {
    assert.equal(markdownFileTarget(link), null, link)
  }
})
