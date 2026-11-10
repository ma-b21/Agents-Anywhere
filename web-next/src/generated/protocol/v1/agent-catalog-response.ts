/* eslint-disable */
/**
 * Generated from protocol 1.0 artifact agent-catalog-response.
 * Do not edit by hand; run `yarn protocol:generate`.
 */

export type Description = string | null
export type Displayname = string
export type Id = string
export type Selectionid = string
/**
 * @maxItems 200
 */
export type Agents = ProtocolAgentItem[]
export type Cwd = string | null
export type Sessionid = string | null
export type Revision = number
export type Runtime = "codex" | "claude" | "opencode" | "acp" | "dsh"
export type Runtimeid = string
export type Servertime = string

export interface ProtocolAgentCatalogResponse {
  catalog: ProtocolAgentCatalog
  serverTime: Servertime
  [k: string]: unknown
}
export interface ProtocolAgentCatalog {
  agents: Agents
  context: ProtocolCatalogContext | null
  revision: Revision
  runtime: Runtime
  runtimeId: Runtimeid
  [k: string]: unknown
}
export interface ProtocolAgentItem {
  description: Description
  displayName: Displayname
  id: Id
  metadata: Metadata
  selectionId: Selectionid
  [k: string]: unknown
}
export interface Metadata {
  [k: string]: unknown
}
export interface ProtocolCatalogContext {
  cwd: Cwd
  sessionId: Sessionid
  [k: string]: unknown
}
