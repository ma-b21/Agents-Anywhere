import assert from "node:assert/strict"
import test from "node:test"
import { CodexDraftStore, codexDraftFor, codexReply, openCodexQuestions, replyAccepted } from "../src/components/session/codex-questions.ts"
import { createInputRequestDrafts } from "../src/components/session/input-request.ts"

const questions = ["环境？", "时间？"].map((title, i) => ({
  id: JSON.stringify(["request_user_input_async", "call_题/1", i]),
  title,
  options: i ? [] : ["预发", "线上"],
}))
const item = {
  id: "aa_1", sessionId: "s", role: "assistant", type: "message",
  source: { runtime: "codex" },
  content: { text: "环境？\n- 预发\n- 线上\n\n时间？", codexQuestions: questions },
}
const done = {
  ...item, id: "b", role: "user", content: { codexReplyIds: questions.map((q) => q.id) },
}

test("a structured Codex menu round trips choices and free text in native order", () => {
  const form = openCodexQuestions([item], "s").get(item.id)
  assert.ok(form.replacesText)
  const drafts = createInputRequestDrafts(form)
  assert.equal(codexReply(form.questions, drafts), null)
  drafts[questions[0].id].optionIds = ["1"]
  assert.equal(codexReply(form.questions, drafts), null)
  const custom = '  明天\n"上午"  '
  drafts[questions[1].id] = { optionIds: [], useCustom: true, customText: custom }
  const replies = questions.map((q, i) => ({
    questionItemId: q.id, question: q.title, answer: i ? custom.trim() : "线上",
  }))
  assert.equal(codexReply(form.questions, drafts),
    "<send_user_message_question_reply>\n" + JSON.stringify(replies) + "\n</send_user_message_question_reply>")
  drafts[questions[0].id].optionIds = ["99"]
  assert.equal(codexReply(form.questions, drafts), null)
})

test("answers from another client or history resolve questions in this session only", () => {
  assert.equal(openCodexQuestions([done, item], "s").size, 0)
  assert.equal(openCodexQuestions([item, { ...item, id: "again" }], "s").size, 1)
  for (const patch of [{ sessionId: "other" }, { source: { runtime: "claude" } }, { status: "failed" }, { role: "assistant" }]) {
    assert.equal(openCodexQuestions([item, { ...done, ...patch }], "s").size, 1)
  }
  const remaining = openCodexQuestions([item, { ...done, content: {codexReplyIds: [questions[0].id]} }], "s").get(item.id)
  assert.equal(remaining.replacesText, false)
  assert.deepEqual(remaining.questions.map(q => q.id), [questions[1].id])
})

test("markdown, damaged menus and non-Codex events stay plain", () => {
  assert.equal(openCodexQuestions([item], "other").size, 0)
  for (const input of [null, [], [questions[0],questions[0]], [{id:"0", title:"?",options:[false]}]]) {
    assert.equal(openCodexQuestions([{ ...item, content: {text:"- Option", codexQuestions:input} }], "s").size, 0)
  }
  assert.equal(openCodexQuestions([{ ...item, role: "user" }], "s").size, 0)
  assert.equal(openCodexQuestions([{ ...item, source: { runtime: "opencode" } }], "s").size, 0)
  const withContext = { ...item, content: { ...item.content, text: "Additional information" } }
  assert.equal(openCodexQuestions([withContext], "s").get(item.id).replacesText, false)
})

test("a rejected operation is retryable even when its RPC succeeded", () => {
  assert.ok(replyAccepted({ ok:true, result:{ok:true} }))
  for (const result of [{ok:false}, {steered:false}, {error:"unavailable"}]) {
    assert.equal(replyAccepted({ok:true,result}),false)
  }
  assert.equal(replyAccepted({ok:false}),false)
})

test("focus, session switches and partial answers retain only unchanged drafts and retries", () => {
  const store = new CodexDraftStore()
  const key = "s.item"
  const menu = openCodexQuestions([item], "s").get(item.id)
  const [first, second] = menu.questions
  const custom = { useCustom: true, customText: "明天", optionIds: [] }
  store.edit(key, first, { useCustom:false, customText:"", optionIds:["1"] })
  store.edit(key, second, custom)
  const content = codexDraftFor(store.read(key), menu).content
  const original = { action:"steer", clientMessageId:"msg_1", content }
  assert.equal(store.begin(key, original), true)
  assert.equal(store.begin(key, original), false)
  store.finish(key, false, [])
  assert.equal(codexDraftFor(store.read("other.item"), menu).content, null)
  store.edit(key, second, { ...custom, customText: "明天  " })
  assert.deepEqual(codexDraftFor(store.read(key), menu).retry, original)
  assert.equal(store.begin(key, { ...original, action:"send" }), false)
  const partial = codexDraftFor(store.read(key), { questions: [second] })
  assert.equal(partial.retry, null)
  assert.match(partial.content, /明天/)
  assert.doesNotMatch(partial.content, /环境/)
  store.edit(key, second, { ...custom, customText: "改日" })
  store.edit(key, second, custom)
  assert.equal(codexDraftFor(store.read(key), menu).retry, null)
  assert.equal(store.begin(key, { ...original, action:"send", clientMessageId:"msg_2" }), true)
  store.finish(key, true, [first.id, second.id])
  assert.equal(codexDraftFor(store.read(key), menu).questions.length, 0)
})
