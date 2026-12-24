import type { ProtocolAgentCatalogResponse } from "@/generated/protocol/v1/agent-catalog-response";
import type { OpenCodeScope } from "@/components/session/opencode-selections";
import { ApiClient, apiClient, apiPath } from "@/lib/api";
import { browserAuthenticatedFetch } from "@/features/auth/web-auth-runtime";
import type {
  AdminDashboardOverviewResponse,
  AdminDashboardSettings,
  AdminDashboardSettingsUpdate,
  AdminDashboardSnapshotResponse,
  ArchiveAllResponse,
  BulkArchiveResponse,
  ArchiveAllScope,
  AttachmentUploadResponse,
  ConnectorCreateResponse,
  ConnectorListResponse,
  ConnectorResponse,
  ConnectorRevokeResponse,
  DeviceRuntimeListResponse,
  DeviceRuntimeView,
  FsListResult,
  FsPreviewSessionResponse,
  FsPreviewTokenCreateResponse,
  FsReadFileResult,
  FsReadTextResult,
  FsWriteResult,
  LastMessageEdit,
  MessageSendOptions,
  PairingClaimResponse,
  PairingPollResponse,
  PairingStartResponse,
  ProtocolEventRecoveryResponse,
  ProtocolCapabilitiesResponse,
  ProtocolModelCatalogResponse,
  ProtocolPermissionCatalogResponse,
  PublicSessionShareResponse,
  ProjectCreateRequest,
  ProjectCreateResponse,
  ProjectDeleteResponse,
  ProjectListResponse,
  ProjectPatchRequest,
  ProjectResponse,
  ProjectSessionListResponse,
  RpcResponse,
  RuntimeTypeListResponse,
  SessionCommandListResponse,
  SessionCreateAndStartRequest,
  SessionCreateRequest,
  SessionCreateResponse,
  SessionCommandResponse,
  SessionListResponse,
  SessionPatchRequest,
  SessionResponse,
  SessionRuntimeStateResponse,
  SessionShareCreateRequest,
  SessionShareCreateResponse,
  SessionSelectionPatchResponse,
  SessionSnapshotResponse,
  SessionTimelineResponse,
  TakeoverResponse,
  TerminalCreateRequest,
  TerminalListResult,
  TerminalListResponse,
  TerminalResponse,
  TerminalSnapshotResult,
  WsTicketResponse,
} from "@/features/dashboard/types";

import type { CliUpdate } from "./cli-update";

export type SessionStateQuery = {
  afterSeq?: number;
  beforeOrderSeq?: number;
  mode?: "changes" | "latest" | "history";
  limit?: number;
};

export type SessionSnapshotRequestOptions = {
  reason?: string;
};

export class DashboardApi {
  constructor(private readonly client: ApiClient = apiClient) {}

  getAdminDashboardOverview(
    token: string,
    query: { from?: string; to?: string; tz?: string } = {},
  ): Promise<AdminDashboardOverviewResponse> {
    return this.client.get<AdminDashboardOverviewResponse>(
      "/admin/dashboard/overview",
      { token, query },
    );
  }

  getAdminDashboardSettings(token: string): Promise<AdminDashboardSettings> {
    return this.client.get<AdminDashboardSettings>("/admin/dashboard/settings", { token });
  }

  updateAdminDashboardSettings(
    token: string,
    body: AdminDashboardSettingsUpdate,
  ): Promise<AdminDashboardSettings> {
    return this.client.patch<AdminDashboardSettings>(
      "/admin/dashboard/settings",
      body,
      { token },
    );
  }

  refreshAdminDashboardToday(
    token: string,
    tz = "Asia/Shanghai",
  ): Promise<AdminDashboardSnapshotResponse> {
    return this.client.post<AdminDashboardSnapshotResponse>(
      "/admin/dashboard/snapshots/today",
      {},
      { token, query: { tz } },
    );
  }

  listConnectors(token: string): Promise<ConnectorListResponse> {
    return this.client.get<ConnectorListResponse>("/connectors", { token });
  }

  createConnector(token: string, name: string): Promise<ConnectorCreateResponse> {
    return this.client.post<ConnectorCreateResponse>("/connectors", { name }, { token });
  }

  getConnector(token: string, connectorId: string): Promise<ConnectorResponse> {
    return this.client.get<ConnectorResponse>(
      `/connectors/${encodeURIComponent(connectorId)}`,
      { token },
    );
  }

  updateConnector(
    token: string,
    connectorId: string,
    body: { name?: string | null },
  ): Promise<ConnectorResponse> {
    return this.client.patch<ConnectorResponse>(
      `/connectors/${encodeURIComponent(connectorId)}`,
      body,
      { token },
    );
  }

  deleteConnector(token: string, connectorId: string): Promise<void> {
    return this.client.delete<void>(
      `/connectors/${encodeURIComponent(connectorId)}`,
      { token },
    );
  }

  revokeConnector(token: string, connectorId: string): Promise<ConnectorRevokeResponse> {
    return this.client.post<ConnectorRevokeResponse>(
      `/connectors/${encodeURIComponent(connectorId)}/revoke`,
      {},
      { token },
    );
  }

  startPairing(body: { serverUrl?: string | null; ttlSeconds?: number }): Promise<PairingStartResponse> {
    return this.client.post<PairingStartResponse>("/pairing/start", body, { auth: false });
  }

  claimPairing(
    token: string,
    body: {
      code: string;
      name?: string;
      serverUrl?: string | null;
      connectorId?: string | null;
      connectorToken?: string | null;
    },
  ): Promise<PairingClaimResponse> {
    return this.client.post<PairingClaimResponse>("/pairing/claim", body, { token });
  }

  pollPairing(pairingId: string): Promise<PairingPollResponse> {
    return this.client.post<PairingPollResponse>("/pairing/poll", { pairingId }, { auth: false });
  }

  listProjects(token: string): Promise<ProjectListResponse> {
    return this.client.get<ProjectListResponse>("/projects", { token });
  }

  createProject(
    token: string,
    body: ProjectCreateRequest,
  ): Promise<ProjectCreateResponse> {
    return this.client.post<ProjectCreateResponse>("/projects", body, { token });
  }

  updateProject(
    token: string,
    projectId: string,
    body: ProjectPatchRequest,
  ): Promise<ProjectResponse> {
    return this.client.patch<ProjectResponse>(
      `/projects/${encodeURIComponent(projectId)}`,
      body,
      { token },
    );
  }

  deleteProject(token: string, projectId: string): Promise<ProjectDeleteResponse> {
    return this.client.delete<ProjectDeleteResponse>(
      `/projects/${encodeURIComponent(projectId)}`,
      { token },
    );
  }

  listProjectSessions(
    token: string,
    projectId: string,
    query: { archived?: boolean; limit?: number; cursor?: string | null } = {},
  ): Promise<ProjectSessionListResponse> {
    return this.client.get<ProjectSessionListResponse>(
      `/projects/${encodeURIComponent(projectId)}/sessions`,
      { token, query },
    );
  }

  archiveProjectSessions(
    token: string,
    projectId: string,
    body: { archived: boolean; scope?: ArchiveAllScope },
  ): Promise<ArchiveAllResponse> {
    return this.client.post<ArchiveAllResponse>(
      `/projects/${encodeURIComponent(projectId)}/sessions/archive-all`,
      body,
      { token },
    );
  }

  listSessions(
    token: string,
    query: { archived: boolean; limit?: number; cursor?: string | null },
  ): Promise<SessionListResponse> {
    return this.client.get<SessionListResponse>("/sessions", { token, query });
  }

  listSessionInventory(token: string): Promise<Pick<SessionListResponse, "sessions" | "serverTime">> {
    return this.client.get("/sessions/list", { token });
  }

  archiveConnectorSessions(
    token: string,
    connectorId: string,
    body: { archived: boolean; scope?: ArchiveAllScope },
  ): Promise<ArchiveAllResponse> {
    return this.client.post<ArchiveAllResponse>(
      `/connectors/${encodeURIComponent(connectorId)}/sessions/archive-all`,
      body,
      { token },
    );
  }

  createSession(
    token: string,
    body: SessionCreateRequest,
  ): Promise<SessionCreateResponse> {
    return this.client.post<SessionCreateResponse>("/sessions", body, { token });
  }

  createAndStartSession(
    token: string,
    body: SessionCreateAndStartRequest,
  ): Promise<SessionCreateResponse> {
    return this.client.post<SessionCreateResponse>("/sessions/create-and-start", body, { token });
  }

  patchSession(
    token: string,
    sessionId: string,
    body: SessionPatchRequest,
  ): Promise<SessionResponse> {
    return this.client.patch<SessionResponse>(
      `/sessions/${encodeURIComponent(sessionId)}/meta`,
      body,
      { token },
    );
  }

  bulkMarkSessionsRead(token: string, ids: string[]): Promise<BulkArchiveResponse> {
    return this.client.post<BulkArchiveResponse>("/sessions/read", ids, { token });
  }

  bulkArchiveSessions(
    token: string,
    ids: string[],
    archived: boolean,
  ): Promise<BulkArchiveResponse> {
    const path = archived ? "/sessions/archive" : "/sessions/unarchive";
    return this.client.post<BulkArchiveResponse>(
      path,
      ids,
      { token },
    );
  }

  markSessionRead(token: string, sessionId: string): Promise<SessionResponse> {
    return this.client
      .post<BulkArchiveResponse>("/sessions/read", [sessionId], { token })
      .then((response) => {
        const session = response.sessions.find((item) => item.id === sessionId);
        if (!session) throw new Error("session read response did not include session");
        return { session, serverTime: response.serverTime };
      });
  }

  getSessionTimeline(
    token: string,
    sessionId: string,
    afterSeqOrQuery: number | SessionStateQuery = 0,
    limit = 500,
  ): Promise<SessionTimelineResponse> {
    const query =
      typeof afterSeqOrQuery === "number"
        ? { mode: "changes", afterSeq: afterSeqOrQuery, limit }
        : { ...afterSeqOrQuery, limit: afterSeqOrQuery.limit ?? limit };
    return this.client.get<SessionTimelineResponse>(
      `/sessions/${encodeURIComponent(sessionId)}/timeline`,
      { token, query },
    );
  }

  getLatestSessionTimeline(
    token: string,
    sessionId: string,
    limit = 100,
  ): Promise<SessionTimelineResponse> {
    return this.getSessionTimeline(token, sessionId, { mode: "latest", limit });
  }

  getSessionTimelineBefore(
    token: string,
    sessionId: string,
    beforeOrderSeq: number,
    limit = 100,
  ): Promise<SessionTimelineResponse> {
    return this.getSessionTimeline(token, sessionId, {
      mode: "history",
      beforeOrderSeq,
      limit,
    });
  }

  getSessionSnapshot(
    token: string,
    sessionId: string,
    limit = 100,
    options: SessionSnapshotRequestOptions = {},
  ): Promise<SessionSnapshotResponse> {
    const reason = options.reason ?? "unspecified";
    console.info("[AgentsAnywhere] session snapshot request", {
      sessionId,
      limit,
      reason,
      requestedAt: new Date().toISOString(),
      stack: new Error().stack,
    });
    return this.client.get<SessionSnapshotResponse>(
      `/sessions/${encodeURIComponent(sessionId)}/snapshot`,
      { token, query: { limit } },
    );
  }

  createSessionShare(
    token: string,
    sessionId: string,
    body: SessionShareCreateRequest,
  ): Promise<SessionShareCreateResponse> {
    return this.client.post<SessionShareCreateResponse>(
      `/sessions/${encodeURIComponent(sessionId)}/shares`,
      body,
      { token },
    );
  }

  getPublicSessionShare(shareId: string): Promise<PublicSessionShareResponse> {
    return this.client.get<PublicSessionShareResponse>(
      `/public/shares/${encodeURIComponent(shareId)}`,
      { auth: false },
    );
  }

  syncSession(token: string, sessionId: string): Promise<RpcResponse<Record<string, unknown>>> {
    return this.client.post<RpcResponse<Record<string, unknown>>>(
      `/sessions/${encodeURIComponent(sessionId)}/sync`,
      {},
      { token },
    );
  }

  getSessionEvents(
    token: string,
    sessionId: string,
    after: string,
  ): Promise<ProtocolEventRecoveryResponse> {
    return this.client.get<ProtocolEventRecoveryResponse>(
      `/sessions/${encodeURIComponent(sessionId)}/events`,
      { token, query: { after } },
    );
  }

  createWsTicket(
    token: string,
    clientId: string,
    sessionId: string,
  ): Promise<WsTicketResponse> {
    return this.client.post<WsTicketResponse>(
      "/ws-ticket",
      { clientId, scope: { sessionId } },
      { token },
    );
  }

  createDashboardWsTicket(token: string, clientId: string): Promise<WsTicketResponse> {
    return this.client.post<WsTicketResponse>(
      "/ws-ticket",
      { clientId, scope: { dashboard: true } },
      { token },
    );
  }

  sessionWebSocketUrl(sessionId: string, ticket: string): string {
    const path = `${apiPath(`/sessions/${encodeURIComponent(sessionId)}/ws`)}?ticket=${encodeURIComponent(ticket)}`;
    if (typeof window === "undefined") return path;
    const url = new URL(path, window.location.origin);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    return url.toString();
  }

  dashboardWebSocketUrl(ticket: string): string {
    const path = `${apiPath("/dashboard/ws")}?ticket=${encodeURIComponent(ticket)}`;
    if (typeof window === "undefined") return path;
    const url = new URL(path, window.location.origin);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    return url.toString();
  }

  connectorFsList(
    token: string,
    connectorId: string,
    body: { root: string; path?: string | null },
  ): Promise<RpcResponse<FsListResult>> {
    return this.client.post<RpcResponse<FsListResult>>(
      `/connectors/${encodeURIComponent(connectorId)}/fs/list`,
      body,
      { token },
    );
  }

  connectorFsReadText(
    token: string,
    connectorId: string,
    root: string,
    path: string,
    maxBytes: number,
  ): Promise<FsReadTextResult> {
    return this.client.post<FsReadTextResult>(
      `/connectors/${encodeURIComponent(connectorId)}/fs/readText`,
      { path, maxBytes },
      { token, query: { root } },
    );
  }

  connectorFsRead(
    token: string,
    connectorId: string,
    root: string,
    path: string,
  ): Promise<RpcResponse<FsReadFileResult>> {
    return this.client.post<RpcResponse<FsReadFileResult>>(
      `/connectors/${encodeURIComponent(connectorId)}/fs/read`,
      { path },
      { token, query: { root } },
    );
  }

  createConnectorFsPreviewToken(
    token: string,
    connectorId: string,
    root: string,
    path: string,
  ): Promise<FsPreviewTokenCreateResponse> {
    return this.client.post<FsPreviewTokenCreateResponse>(
      `/connectors/${encodeURIComponent(connectorId)}/fs/preview-token`,
      { path },
      { token, query: { root } },
    );
  }

  createConnectorFsPreviewSession(previewToken: string): Promise<FsPreviewSessionResponse> {
    return this.client.post<FsPreviewSessionResponse>(
      "/connectors/fs/preview-session",
      { previewToken },
      { auth: false },
    );
  }

  connectorFsPreviewReadText(previewAccessToken: string, maxBytes: number): Promise<FsReadTextResult> {
    return this.client.post<FsReadTextResult>(
      "/connectors/fs/preview/readText",
      { previewAccessToken, maxBytes },
      { auth: false },
    );
  }

  connectorFsPreviewRead(previewAccessToken: string): Promise<RpcResponse<FsReadFileResult>> {
    return this.client.post<RpcResponse<FsReadFileResult>>(
      "/connectors/fs/preview/read",
      { previewAccessToken },
      { auth: false },
    );
  }

  connectorFsWrite(
    token: string,
    connectorId: string,
    root: string,
    body: { path: string; content: string; ifMatch?: string },
  ): Promise<RpcResponse<FsWriteResult>> {
    return this.client.post<RpcResponse<FsWriteResult>>(
      `/connectors/${encodeURIComponent(connectorId)}/fs/write`,
      body,
      { token, query: { root } },
    );
  }

  async downloadBlob(token: string | null, url: string): Promise<Blob> {
    const response = await browserAuthenticatedFetch(url, token);
    if (!response.ok) throw new Error(await response.text());
    return response.blob();
  }

  connectorTerminalList(token: string, connectorId: string): Promise<TerminalListResponse> {
    return this.client.get<TerminalListResponse>(
      `/connectors/${encodeURIComponent(connectorId)}/terminals`,
      { token },
    );
  }

  connectorTerminalCreate(
    token: string,
    connectorId: string,
    root: string,
    body: TerminalCreateRequest,
  ): Promise<TerminalResponse> {
    return this.client.post<TerminalResponse>(
      `/connectors/${encodeURIComponent(connectorId)}/terminals`,
      body,
      { token, query: { root } },
    );
  }

  connectorTerminalListV2(token: string, connectorId: string): Promise<RpcResponse<TerminalListResult>> {
    return this.client.get<RpcResponse<TerminalListResult>>(
      `/connectors/${encodeURIComponent(connectorId)}/terminals-v2`,
      { token },
    );
  }

  connectorTerminalCreateV2(
    token: string,
    connectorId: string,
    root: string,
    body: TerminalCreateRequest,
  ): Promise<RpcResponse<TerminalResponse["terminal"]>> {
    return this.client.post<RpcResponse<TerminalResponse["terminal"]>>(
      `/connectors/${encodeURIComponent(connectorId)}/terminals-v2`,
      body,
      { token, query: { root } },
    );
  }

  connectorTerminalRename(
    token: string,
    connectorId: string,
    terminalId: string,
    label: string,
  ): Promise<TerminalResponse> {
    return this.client.patch<TerminalResponse>(
      `/connectors/${encodeURIComponent(connectorId)}/terminals/${encodeURIComponent(terminalId)}`,
      { label },
      { token },
    );
  }

  connectorTerminalClose(
    token: string,
    connectorId: string,
    terminalId: string,
  ): Promise<TerminalResponse> {
    return this.client.delete<TerminalResponse>(
      `/connectors/${encodeURIComponent(connectorId)}/terminals/${encodeURIComponent(terminalId)}`,
      { token },
    );
  }

  connectorTerminalCloseV2(
    token: string,
    connectorId: string,
    terminalId: string,
    signal?: AbortSignal,
  ): Promise<RpcResponse<unknown>> {
    return this.client.delete<RpcResponse<unknown>>(
      `/connectors/${encodeURIComponent(connectorId)}/terminals-v2/${encodeURIComponent(terminalId)}`,
      { token, signal },
    );
  }

  connectorTerminalRenameV2(
    token: string,
    connectorId: string,
    terminalId: string,
    label: string,
  ): Promise<RpcResponse<TerminalResponse["terminal"]>> {
    return this.client.patch<RpcResponse<TerminalResponse["terminal"]>>(
      `/connectors/${encodeURIComponent(connectorId)}/terminals-v2/${encodeURIComponent(terminalId)}`,
      { label },
      { token },
    );
  }

  connectorTerminalSetPersistenceV2(
    token: string,
    connectorId: string,
    terminalId: string,
    persistent: boolean,
  ): Promise<RpcResponse<TerminalResponse["terminal"]>> {
    return this.client.patch<RpcResponse<TerminalResponse["terminal"]>>(
      `/connectors/${encodeURIComponent(connectorId)}/terminals-v2/${encodeURIComponent(terminalId)}/persistence`,
      { persistent },
      { token },
    );
  }

  connectorTerminalResize(
    token: string,
    connectorId: string,
    terminalId: string,
    cols: number,
    rows: number,
  ): Promise<TerminalResponse> {
    return this.client.post<TerminalResponse>(
      `/connectors/${encodeURIComponent(connectorId)}/terminals/${encodeURIComponent(terminalId)}/resize`,
      { cols, rows },
      { token },
    );
  }

  connectorTerminalResizeV2(
    token: string,
    connectorId: string,
    terminalId: string,
    cols: number,
    rows: number,
  ): Promise<RpcResponse<unknown>> {
    return this.client.post<RpcResponse<unknown>>(
      `/connectors/${encodeURIComponent(connectorId)}/terminals-v2/${encodeURIComponent(terminalId)}/resize`,
      { cols, rows },
      { token },
    );
  }

  connectorTerminalWriteV2(
    token: string,
    connectorId: string,
    terminalId: string,
    dataBase64: string,
  ): Promise<RpcResponse<unknown>> {
    return this.client.post<RpcResponse<unknown>>(
      `/connectors/${encodeURIComponent(connectorId)}/terminals-v2/${encodeURIComponent(terminalId)}/write`,
      { dataBase64 },
      { token },
    );
  }

  connectorTerminalSnapshotV2(
    token: string,
    connectorId: string,
    terminalId: string,
    fromSeq = 0,
  ): Promise<RpcResponse<TerminalSnapshotResult>> {
    return this.client.get<RpcResponse<TerminalSnapshotResult>>(
      `/connectors/${encodeURIComponent(connectorId)}/terminals-v2/${encodeURIComponent(terminalId)}/snapshot`,
      { token, query: { fromSeq } },
    );
  }

  enableTakeover(token: string, sessionId: string): Promise<TakeoverResponse> {
    return this.client.post<TakeoverResponse>(
      `/sessions/${encodeURIComponent(sessionId)}/takeover`,
      {},
      { token },
    );
  }

  disableTakeover(token: string, sessionId: string): Promise<TakeoverResponse> {
    return this.client.delete<TakeoverResponse>(
      `/sessions/${encodeURIComponent(sessionId)}/takeover`,
      { token },
    );
  }

  interruptSession(token: string, sessionId: string): Promise<RpcResponse<unknown>> {
    return this.client.post<RpcResponse<unknown>>(
      `/sessions/${encodeURIComponent(sessionId)}/runtime/interrupt`,
      {},
      { token },
    );
  }

  getSessionCommands(
    token: string,
    sessionId: string,
    options: { query?: string; limit?: number } = {},
  ): Promise<SessionCommandListResponse> {
    void options;
    return this.client.get<SessionCommandListResponse>(
      `/sessions/${encodeURIComponent(sessionId)}/runtime/commands`,
      { token },
    );
  }

  sendSessionCommand(
    token: string,
    sessionId: string,
    command: string,
    options: { args?: string[]; raw?: string; clientCommandId?: string } = {},
  ): Promise<SessionCommandResponse> {
    return this.client.post<SessionCommandResponse>(
      `/sessions/${encodeURIComponent(sessionId)}/runtime/commands`,
      {
        command,
        ...(options.args && options.args.length > 0 ? { args: options.args } : {}),
        ...(options.raw ? { raw: options.raw } : {}),
        ...(options.clientCommandId ? { clientCommandId: options.clientCommandId } : {}),
      },
      { token },
    );
  }

  respondInteraction(
    token: string,
    sessionId: string,
    noticeId: string,
    actionId: string,
    input?: Record<string, unknown> | null,
  ): Promise<RpcResponse<unknown>> {
    return this.client.post<RpcResponse<unknown>>(
      `/sessions/${encodeURIComponent(sessionId)}/runtime/notices/${encodeURIComponent(noticeId)}/respond`,
      { actionId, ...(input ? { input } : {}) },
      { token },
    );
  }

  sendSessionMessage(
    token: string,
    sessionId: string,
    content: string,
    options: MessageSendOptions = {},
  ): Promise<RpcResponse<unknown>> {
    const { attachments, clientMessageId } = options;
    return this.client.post<RpcResponse<unknown>>(
      `/sessions/${encodeURIComponent(sessionId)}/runtime/messages`,
      {
        content,
        ...(attachments && attachments.length > 0 ? { attachments } : {}),
        ...(clientMessageId ? { clientMessageId } : {}),
        ...(options.selections ? { selections: options.selections } : {}),
      },
      { token },
    );
  }

  async editLastMessage(token: string, sessionId: string, request: LastMessageEdit): Promise<void> {
    const response = await this.client.post<RpcResponse<{ ok?: boolean; message?: string; error?: unknown }>>(
      `/sessions/${encodeURIComponent(sessionId)}/runtime/messages/edit-last`,
      request,
      { token },
    );
    if (!response.ok || !response.result || response.result.ok === false || response.result.error != null) {
      throw new Error(response.error?.message || response.result?.message || "Message edit was not confirmed");
    }
  }

  async steerSessionMessage(
    token: string,
    sessionId: string,
    content: string,
    options: MessageSendOptions = {},
  ): Promise<RpcResponse<unknown>> {
    const { attachments, clientMessageId } = options;
    const response = await this.client.post<RpcResponse<unknown>>(
      `/sessions/${encodeURIComponent(sessionId)}/runtime/steer`,
      {
        content,
        ...(attachments && attachments.length > 0 ? { attachments } : {}),
        ...(clientMessageId ? { clientMessageId } : {}),
      },
      { token },
    );
    // The RPC envelope can succeed while the runtime rejects the operation.
    const result = response.result;
    if (response.ok === false) {
      throw new Error(response.error?.message || response.error?.code || "Steer request failed");
    }
    if (result && typeof result === "object") {
      const operation = result as { ok?: unknown; steered?: unknown; message?: unknown; code?: unknown; error?: unknown };
      if (operation.ok === false || operation.steered === false || operation.error != null) {
        const error = operation.error as { message?: unknown; code?: unknown } | null;
        const message = [operation.message, error?.message, operation.error, operation.code, error?.code]
          .find((value): value is string => typeof value === "string" && value.trim().length > 0);
        throw new Error(message || "Steer request failed");
      }
    }
    return response;
  }

  getSessionRuntimeState(
    token: string,
    sessionId: string,
  ): Promise<SessionRuntimeStateResponse> {
    return this.client.get<SessionRuntimeStateResponse>(
      `/sessions/${encodeURIComponent(sessionId)}/runtime/state`,
      { token },
    );
  }

  getSessionRuntimeCapabilities(
    token: string,
    sessionId: string,
  ): Promise<ProtocolCapabilitiesResponse> {
    return this.client.get<ProtocolCapabilitiesResponse>(
      `/sessions/${encodeURIComponent(sessionId)}/runtime/capabilities`,
      { token },
    );
  }

  updateSessionSelections(
    token: string,
    sessionId: string,
    selections: Record<string, string | null>,
  ): Promise<SessionSelectionPatchResponse> {
    return this.client.patch<SessionSelectionPatchResponse>(
      `/sessions/${encodeURIComponent(sessionId)}/runtime/selections`,
      { selections },
      { token },
    );
  }

  async getOpenCodeCatalogs(token: string, scope: OpenCodeScope, search: string, refresh: boolean) {
    const base = scope.sessionId
      ? `/sessions/${encodeURIComponent(scope.sessionId)}/runtime/catalogs`
      : `/connectors/${encodeURIComponent(scope.connectorId)}/runtimes/${encodeURIComponent(scope.runtimeId)}/catalogs`;
    const query = {
      limit: 200,
      ...(scope.sessionId ? {} : { cwd: scope.cwd }),
      ...(search ? { query: search } : {}),
      ...(refresh ? { refresh: true } : {}),
    };
    const [agents, models] = await Promise.all([
      this.client.get<ProtocolAgentCatalogResponse>(base + "/agent", { token, query }),
      this.client.get<ProtocolModelCatalogResponse>(base + "/model", { token, query }),
    ]);
    return { agents: agents.catalog, models: models.catalog };
  }

  getSessionModelCatalog(
    token: string,
    sessionId: string,
  ): Promise<ProtocolModelCatalogResponse> {
    return this.client.get<ProtocolModelCatalogResponse>(
      `/sessions/${encodeURIComponent(sessionId)}/runtime/catalogs/model`,
      { token },
    );
  }

  getSessionPermissionCatalog(
    token: string,
    sessionId: string,
  ): Promise<ProtocolPermissionCatalogResponse> {
    return this.client.get<ProtocolPermissionCatalogResponse>(
      `/sessions/${encodeURIComponent(sessionId)}/runtime/catalogs/permission`,
      { token },
    );
  }

  uploadSessionAttachments(
    token: string,
    sessionId: string,
    files: File[],
  ): Promise<AttachmentUploadResponse> {
    const form = new FormData();
    for (const file of files) form.append("files", file, file.name);
    return this.client.post<AttachmentUploadResponse>(
      `/sessions/${encodeURIComponent(sessionId)}/attachments`,
      form,
      { token },
    );
  }

  getConnectorRuntimeCapabilities(
    token: string,
    connectorId: string,
    runtimeId: string,
  ): Promise<ProtocolCapabilitiesResponse> {
    return this.client.get<ProtocolCapabilitiesResponse>(
      `/connectors/${encodeURIComponent(connectorId)}/runtimes/${encodeURIComponent(runtimeId)}/capabilities`,
      { token },
    );
  }

  getConnectorRuntimeModelCatalog(
    token: string,
    connectorId: string,
    runtimeId: string,
  ): Promise<ProtocolModelCatalogResponse> {
    return this.client.get<ProtocolModelCatalogResponse>(
      `/connectors/${encodeURIComponent(connectorId)}/runtimes/${encodeURIComponent(runtimeId)}/catalogs/model`,
      { token },
    );
  }

  getConnectorRuntimePermissionCatalog(
    token: string,
    connectorId: string,
    runtimeId: string,
  ): Promise<ProtocolPermissionCatalogResponse> {
    return this.client.get<ProtocolPermissionCatalogResponse>(
      `/connectors/${encodeURIComponent(connectorId)}/runtimes/${encodeURIComponent(runtimeId)}/catalogs/permission`,
      { token },
    );
  }

  connectorCliUpdate(
    token: string,
    connectorId: string,
    runtimeId: string,
    version?: string,
  ): Promise<CliUpdate> {
    const path = `/connectors/${encodeURIComponent(connectorId)}/runtimes/${encodeURIComponent(runtimeId)}/cli-update`;
    return version === undefined
      ? this.client.get<CliUpdate>(path, { token })
      : this.client.post<CliUpdate>(path, { version }, { token });
  }

  getConnectorRuntimes(
    token: string,
    connectorId: string,
  ): Promise<DeviceRuntimeListResponse> {
    return this.client.get<DeviceRuntimeListResponse>(
      `/connectors/${encodeURIComponent(connectorId)}/runtimes`,
      { token },
    );
  }

  getConnectorRuntimeTypes(
    token: string,
    connectorId: string,
  ): Promise<RuntimeTypeListResponse> {
    return this.client.get<RuntimeTypeListResponse>(
      `/connectors/${encodeURIComponent(connectorId)}/runtime-types`,
      { token },
    );
  }

  discoverConnectorRuntimeTypes(
    token: string,
    connectorId: string,
  ): Promise<RuntimeTypeListResponse> {
    return this.client.post<RuntimeTypeListResponse>(
      `/connectors/${encodeURIComponent(connectorId)}/runtime-types/discover`,
      {},
      { token },
    );
  }

  discoverConnectorRuntimes(
    token: string,
    connectorId: string,
  ): Promise<DeviceRuntimeListResponse> {
    return this.client.post<DeviceRuntimeListResponse>(
      `/connectors/${encodeURIComponent(connectorId)}/runtimes/discover`,
      {},
      { token },
    );
  }

  createConnectorRuntime(
    token: string,
    connectorId: string,
    payload: {
      runtimeType: string;
      name: string;
      config: Record<string, unknown>;
      active?: boolean;
    },
  ): Promise<DeviceRuntimeView> {
    return this.client.post<DeviceRuntimeView>(
      `/connectors/${encodeURIComponent(connectorId)}/runtimes`,
      payload,
      { token },
    );
  }

  renameConnectorRuntime(
    token: string,
    connectorId: string,
    runtimeId: string,
    name: string,
  ): Promise<DeviceRuntimeView> {
    return this.client.patch<DeviceRuntimeView>(
      `/connectors/${encodeURIComponent(connectorId)}/runtimes/${encodeURIComponent(runtimeId)}`,
      { name },
      { token },
    );
  }

  putConnectorRuntimeConfig(
    token: string,
    connectorId: string,
    runtimeId: string,
    config: Record<string, unknown>,
  ): Promise<DeviceRuntimeView> {
    return this.client.put<DeviceRuntimeView>(
      `/connectors/${encodeURIComponent(connectorId)}/runtimes/${encodeURIComponent(runtimeId)}/config`,
      { config },
      { token },
    );
  }

  setConnectorRuntimeActive(
    token: string,
    connectorId: string,
    runtimeId: string,
    active: boolean,
  ): Promise<DeviceRuntimeView> {
    return this.client.put<DeviceRuntimeView>(
      `/connectors/${encodeURIComponent(connectorId)}/runtimes/${encodeURIComponent(runtimeId)}/active`,
      { active },
      { token },
    );
  }

  deleteConnectorRuntimeConfig(
    token: string,
    connectorId: string,
    runtimeId: string,
  ): Promise<DeviceRuntimeView> {
    return this.client.delete<DeviceRuntimeView>(
      `/connectors/${encodeURIComponent(connectorId)}/runtimes/${encodeURIComponent(runtimeId)}/config`,
      { token },
    );
  }

}

export const dashboardApi = new DashboardApi();
