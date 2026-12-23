import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { createRequire } from "node:module"
import test, { after } from "node:test"
import vm from "node:vm"
import React, { act } from "react"
import { JSDOM } from "jsdom"
import ts from "typescript"
import { createOutcome, openCodeCommand, nativeSelectionState, projectKey, matchesCatalog, modelName, sourceChallenge } from "../src/components/session/opencode-selections.ts"
import { evaluateFields, readTypedForm } from "../src/components/session/opencode-typed-form.ts"

const { window } = new JSDOM("<!doctype html><body></body>")
const { document } = window
const previous = { window: globalThis.window, document: globalThis.document, act: globalThis.IS_REACT_ACT_ENVIRONMENT }
Object.assign(globalThis, { window, document, IS_REACT_ACT_ENVIRONMENT: true })
const { createRoot } = await import("react-dom/client")
after(() => {
  Object.assign(globalThis, { window: previous.window, document: previous.document, IS_REACT_ACT_ENVIRONMENT: previous.act })
  window.close()
})
const require = createRequire(import.meta.url)
const plain = (value) => JSON.parse(JSON.stringify(value))
const render = React.createElement
function load(file, stubs) {
  const source = readFileSync(new URL("../src/components/session/" + file, import.meta.url), "utf8")
  const { outputText } = ts.transpileModule(source, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX,
  } })
  const context = vm.createContext({ window, document, TextEncoder, exports: {}, require: name => stubs[name] ?? require(name) })
  vm.runInContext(outputText, context, { filename: file })
  return context.exports
}
const shared = {
  "next-intl": { useTranslations: () => (key) => key },
  "@/components/ui/button": { Button: ({ variant, size, ...props }) => render("button", props) },
  "@/components/ui/input": { Input: (props) => render("input", props) },
  "@/lib/utils": { cn: (...a) => a.filter(Boolean).join(" ") },
}
const card = load("session-approval-card.tsx", {
  ...shared,
  "./opencode-typed-form": { readTypedForm },
  "./opencode-typed-form-view": load("opencode-typed-form-view.tsx", {
    ...shared, "./opencode-typed-form": { evaluateFields },
  }),
  "@/components/ui/checkbox": {}, "@/components/ui/radio-group": {},
  "@/components/session/input-request": load("input-request.ts", {}),
})
const mount = (t) => {
  const container = document.createElement("div")
  document.body.append(container)
  const root = createRoot(container)
  t.after(async () => { await act(() => root.unmount()); container.remove() })
  return { container, show: async (component, props) => act(() => root.render(render(component, props))) }
}
const options = [{value:"x",label:"Choice X"}, {value:"y",label:"Choice Y"}]
const form = (fields, version = 1) => ({
  noticeId:"card", interactionType:"input_request", title:"Choose", type:"interaction", status:"open",
  actions: [{actionId:"submit",input:{required:true,uiSchema:{component:"typedForm",version,fields}}}],
})
const fields = [
  {key:"mode",type:"string",options,required:true},
  {key:"keep",type:"boolean",required:true,default:false},
  {key:"count",type:"integer",minimum:0,maximum:10,required:true,when:[{key:"keep",op:"eq",value:false}]},
  {key:"tags",type:"multiselect",custom:true,options,minItems:1,required:true},
  {key:"note",type:"string",when:[{key:"mode",op:"neq",value:"x"}]},
]

test("ordered conditions clear inactive drafts, optional values and defaults preserve JSON types", () => {
  const schema = readTypedForm(form(fields))
  const start = evaluateFields(schema,new Map())
  assert.equal(start.drafts.has("note"),false)
  assert.equal(start.payload,null)
  const next = evaluateFields(schema,new Map(start.drafts).set("mode",{value:"y"}).set("count",{value:"0"})
    .set("tags",{value:["x"],custom:"z"}).set("note",{value:"optional"}))
  assert.deepEqual(next.payload,{answers:{mode:"y",keep:false,count:0,tags:["x","z"],note:"optional"}})
  const hidden = evaluateFields(schema,new Map(next.drafts).set("mode",{value:"x"}).set("keep",{value:true}))
  assert.deepEqual(hidden.payload,{answers:{mode:"x",keep:true,tags:["x","z"]}})
  assert.equal(evaluateFields(schema,new Map(hidden.drafts).set("keep",{value:false})).payload,null)
  assert.equal(evaluateFields(schema,new Map(next.drafts).set("count",{value:"0.1"})).payload,null)
  assert.equal(evaluateFields(schema,new Map(next.drafts).set("tags",{value:["x"],custom:"x"})).payload,null)
})

test("unsupported fields fail closed, valid bounded forms work without compiling native patterns", () => {
  for (const field of [{type:"external"},{type:"string",hidden:true},{type:"string",pattern:"(a+)+"},
    {type:"string",key:"__proto__"},{type:"string",when:[{key:"later",op:"eq",value:1}]}]) {
    assert.equal(readTypedForm(form([{key:"x",...field}])),null)
  }
  const schema = readTypedForm(form([
    {key:"code",type:"string",pattern:"^[A-Z0-9]{2,4}$",required:true},
    {key:"day",type:"string",format:"date"},
    {key:"rate",type:"number",default:0.5},
  ]))
  const draft = new Map().set("code",{value:"A4"}).set("day",{value:"2024-02-29"})
  assert.deepEqual(evaluateFields(schema,draft).payload,{answers:{code:"A4",day:"2024-02-29",rate:0.5}})
  assert.equal(evaluateFields(schema,new Map(draft).set("day",{value:"2023-02-29"})).payload,null)
  assert.equal(evaluateFields(schema,new Map(draft).set("code",{value:"bad"})).payload,null)
  assert.equal(evaluateFields(schema,new Map(draft).set("rate",{})).payload.answers.rate,undefined)
})

test("actual typed card dispatches a single typed payload and unsupported revisions have no submit", async t => {
  const { show, container } = mount(t)
  const sent = []
  const props = {notice:form(fields), resolvingNoticeId:null,resolvingActionId:null,onRespondInteraction:(...args) => sent.push(plain(args))}
  await show(card.InteractionCard,props)
  const button = () => [...container.querySelectorAll("button")].find((item) => item.textContent === "inputRequestSubmit")
  assert.ok(button().disabled)
  await act(() => container.querySelector('input[type="radio"]').click())
  const count = container.querySelector('input[aria-label="count"]')
  await act(() => {
    Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype,"value").set.call(count,"0")
    count.dispatchEvent(new window.Event("input",{bubbles:true}))
  })
  await act(() => container.querySelector('input[type="checkbox"]').click())
  assert.ok(!button().disabled)
  await act(() => button().click())
  assert.deepEqual(sent,[["card","submit",{answers:{mode:"x",keep:false,count:0,tags:["x"]}}]])
  await show(card.InteractionCard,{...props,resolvingNoticeId:"card"})
  assert.ok(button().disabled)
  await show(card.InteractionCard,{...props,notice:form(fields,2)})
  assert.equal(button(),undefined)
  assert.match(container.textContent,/nativeOnly/)
})

test("permission card renders plain resources and sends once or reject with no implicit answer", async t => {
  const { show, container } = mount(t)
  const sent = []
  const notice = { ...form([]),interactionType:"approval",message:"<script>example</script>\n第二条资源",
    actions:["once","reject"].map((actionId) => ({actionId,input:{required:false}})) }
  await show(card.InteractionCard,{notice,resolvingNoticeId:null,resolvingActionId:null,onRespondInteraction:(...args) => sent.push(args)})
  assert.equal(container.querySelector("script"),null)
  assert.ok(container.textContent.includes(notice.message))
  for (const button of container.querySelectorAll("button")) await act(() => button.click())
  assert.deepEqual(sent,[["card","once",undefined],["card","reject",undefined]])
})

test("source confirmation only accepts a complete native challenge and scopes catalogs by project and runtime", () => {
  const confirmation = "ab".repeat(32)
  const runtime = { runtimeType:"opencode",error:{code:"source_continuity_unverified",
    message:"OpenCode source is quarantined; verify the source before importing; set sourceDecision=continue/new and sourceConfirmation="+confirmation+" in runtime configuration"}}
  assert.deepEqual(sourceChallenge(runtime),{confirmation,choices:["continue","new"]})
  assert.equal(sourceChallenge({...runtime,runtimeType:"codex"}),null)
  assert.equal(sourceChallenge({...runtime,error:{message:runtime.error.message+"x"}}),null)
  const scope = { connectorId:"c",runtimeId:"r",cwd:"D:/中文 文件" }
  const response = {runtime:"opencode",runtimeId:"r",context:{cwd:scope.cwd}}
  assert.ok(matchesCatalog(scope,response))
  assert.ok(!matchesCatalog({...scope,runtimeId:"r2"},response))
  assert.ok(!matchesCatalog({...scope,cwd:"other"},response))
  assert.ok(!matchesCatalog({...scope,sessionId:"s"},response))
  assert.notEqual(projectKey(scope),projectKey({...scope,connectorId:"other"}))
  assert.equal(modelName('opencode-model:["provider","id","deep"]'),"id · deep")
  assert.equal(modelName("opencode-model:broken"),"")
})

test("capability refresh cannot attach an old session's send button to the new session", async t => {
  const { show, container } = mount(t)
  const waiting = []
  const api = {getSessionRuntimeCapabilities: (_,sessionId) => new Promise((resolve) => waiting.push(() => resolve({
    capabilitySet:{capabilities:[{capabilityId:sessionId === "a" ? "session.send_message" : "session.steer",
      scope:"session",runtime:"opencode",runtimeId:"r",sessionId,supported:true,available:true,allowed:true},
      {capabilityId:"session.interrupt",scope:"session",runtime:"opencode",runtimeId:"r",sessionId,supported:true,available:true,allowed:true}]},
  })))}
  const { useOpenCodeCapabilities } = load("use-opencode-capabilities.ts",{"@/features/dashboard/api":{dashboardApi:api}})
  const Harness = ({id}) => {
    const live = useOpenCodeCapabilities("token",id,"r",id === "a" ? "idle" : "running",true,true)
    return render("span",null,live.caps?.capabilities[0].capabilityId)
  }
  await show(Harness,{id:"a"})
  await show(Harness,{id:"b"})
  await act(async () => waiting[1]())
  await act(async () => waiting[0]())
  assert.equal(container.textContent,"session.steer")
})

test("native creation success omits ok, incomplete acknowledgements stay uncertain", () => {
  const ack = {created:true,accepted:true,deliveryStatus:"accepted"}
  assert.equal(createOutcome(ack),"accepted")
  assert.equal(createOutcome({...ack,ok:false}),"unknown")
  assert.equal(createOutcome({...ack,created:false}),"unknown")
  assert.equal(createOutcome({...ack,deliveryStatus:"rejected"}),"rejected")
  assert.equal(createOutcome(null),"unknown")
})

test("a custom answer keeps its prefix while typing through an existing option", async t => {
  const { show, container } = mount(t)
  const sent = []
  const notice = form([{type:"string",key:"color",required:true,custom:true,options:[{label:"Red",value:"Red"}]}])
  await show(card.InteractionCard,{notice,resolvingNoticeId:null,resolvingActionId:null,onRespondInteraction:(...args) => sent.push(plain(args))})
  const input = container.querySelector('input[aria-label="custom"]')
  for (const ch of "Reddish") {
    await act(() => {
      Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype,"value").set.call(input,input.value + ch)
      input.dispatchEvent(new window.Event("input",{bubbles:true}))
    })
  }
  assert.equal(input.value,"Reddish")
  await act(() => container.querySelector("button").click())
  assert.deepEqual(sent,[["card","submit",{answers:{color:"Reddish"}}]])
  await act(() => container.querySelector('input[type="radio"]').click())
  assert.equal(input.value,"")
})

test("native actions need the current scope, complete capabilities and a fresh check on focus", async t => {
  const { show, container } = mount(t)
  const waiters = []
  const api = {getSessionRuntimeCapabilities: () => new Promise((resolve) => waiters.push(resolve))}
  const {confirmedOpenCodeActions, useOpenCodeCapabilities} = load("use-opencode-capabilities.ts", {
    "@/features/dashboard/api": {dashboardApi:api},
  })
  const make = (capabilityId) => ({
    capabilityId, scope:"session", runtime:"opencode", runtimeId:"r", sessionId:"s",
    available:true, allowed:true, supported:true,
  })
  const send = make("session.send_message")
  for (const invalid of [{...send,scope:"runtime"},{...send,sessionId:"old"},{...send,allowed:false}]) {
    assert.equal(confirmedOpenCodeActions({capabilities:[invalid]},"s","r","idle"),false)
  }
  assert.equal(confirmedOpenCodeActions({capabilities:[make("session.steer")]},"s","r","running"),false)
  assert.equal(confirmedOpenCodeActions({capabilities:[send]},"s","r","waiting_approval"),false)
  const Harness = () => {
    const live = useOpenCodeCapabilities("fixture","s","r","idle",true,false)
    return render("span",null,live.caps ? "active" : "waiting")
  }
  await show(Harness,{})
  await act(async () => waiters.shift()({ capabilitySet:{capabilities:[send]} }))
  assert.equal(container.textContent,"active")
  await act(() => window.dispatchEvent(new window.Event("focus")))
  assert.equal(container.textContent,"waiting")
  await act(async () => waiters.shift()({ capabilitySet:{capabilities:[send]} }))
  assert.equal(container.textContent,"active")
})

test("unknown commands stay separate from file paths and stale selection results do not overwrite newer state", () => {
  assert.equal(openCodeCommand("  /home/me/a.md explain"),false)
  for(const v of ["/unknown"," /unknown\ntext","/compact","/unknown /a/b"]) assert.equal(openCodeCommand(v),true)
  const current = {runtime:"opencode", runtimeId:"r", sessionId:"s", updatedSeq:12, selections:{agent:"build"}}
  for(const delayed of [null,{...current,updatedSeq:11},{...current,runtimeId:"other"},{...current,sessionId:"other"}]) {
    assert.equal(nativeSelectionState(current,delayed,"s","r"),current)
  }
  const next = {...current, updatedSeq:13, selections:{agent:"plan"}}
  assert.equal(nativeSelectionState(current,next,"s","r"),next)
})

test("integer answers keep decimal precision and required empty multi-select can submit",()=>{
  const schema = readTypedForm(form([{type:"integer",key:"i",required:true},
    {type:"multiselect",key:"empty",options:[],required:true},{type:"multiselect",key:"optional",options:[]}]))
  const answer = value => evaluateFields(schema,new Map([["i",{value}]])).payload
  for(const value of ["1e-999","1.0000000000000001","1e309","0.1"]) assert.equal(answer(value),null)
  assert.deepEqual(plain(answer("10e-1")),{answers:{i:1,empty:[]}})
})
