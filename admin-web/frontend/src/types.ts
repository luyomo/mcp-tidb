export interface Connection {
  id: number
  sub: string
  /** Optional human-readable cluster name; falls back to `#id` in the UI. */
  cluster_name: string | null
  db_name: string
  db_type: string
  endpoint: string
  port: number
  description: string | null
  /** Region this deployment serves. */
  region: string
  /** True when the endpoint is reachable from any region (a public endpoint). */
  is_public: boolean
  /** private_endpoints.id when reached over PrivateLink; null = public. */
  private_endpoint_id: number | null
}

export interface ConnectionUser {
  id: number
  pt_id: number
  user_name: string
  description: string | null
}

export interface ConnectionPayload {
  /** Optional human-readable cluster name. */
  cluster_name: string
  db_name: string
  db_type: string
  endpoint: string
  port: number
  description: string
  /** True when the endpoint is reachable from any region. */
  is_public: boolean
  /** private_endpoints.id when reached over PrivateLink; null = public. */
  private_endpoint_id: number | null
}

export interface ConnectionCreatePayload extends ConnectionPayload {
  user_name: string
  password: string
  user_description: string
  /** base64-encoded `K_user`, derived from the master passphrase in the browser. */
  k_user: string
}

export interface ConnectionUserPayload {
  user_name: string
  password: string
  description: string
  /** base64-encoded `K_user`, derived from the master passphrase in the browser. */
  k_user: string
}

export interface ConnectionUserUpdatePayload {
  user_name?: string
  password?: string
  description?: string
  /** Required only when `password` is set. */
  k_user?: string
}

export interface ConnectionTestPayload {
  db_name: string
  db_type: string
  endpoint: string
  port: number
  user_name: string
  password: string
}

export interface ConnectionTestResult {
  ok: boolean
  message: string
  server_version: string | null
}

export interface PassphraseVerifyResult {
  ok: boolean
}

export interface UnlockResult {
  ok: boolean
  message: string | null
  credentials: number | null
  /** Seconds until the unlock auto-locks, or `null` when it never expires. */
  expires_in: number | null
}

/** Outcome of revoking unlock state before its TTL elapses. */
export interface LockResult {
  ok: boolean
  locked: number
  message: string | null
}

/** One stored credential (key) and the connection profile it belongs to. */
export interface KeyInfo {
  user_id: number
  pt_id: number
  user_name: string
  description: string | null
  /** Optional human-readable cluster name; falls back to `#pt_id` in the UI. */
  cluster_name: string | null
  db_name: string
  db_type: string
  endpoint: string
  port: number
  /** Region that can reach the endpoint (routing hint), e.g. `us-east-1`. */
  region: string
  /** True when the endpoint is reachable from any region. */
  is_public: boolean
  /** Whether the MCP server currently holds this key in memory. */
  unlocked: boolean
  /** False when a passphrase reset cleared this credential; it needs re-registering. */
  has_secret: boolean
}

export interface KeysResult {
  /** False when the MCP server (unlock state) could not be reached. */
  unlock_available: boolean
  /** Why the unlock state is unavailable: auth rejection or unreachable (R24). */
  unlock_message?: string | null
  keys: KeyInfo[]
}

/** Outcome of re-encrypting every credential under a new master passphrase. */
export interface PassphraseChangeResult {
  ok: boolean
  credentials: number
}

/** Outcome of a forgotten-passphrase reset (cleared credential envelopes). */
export interface PassphraseResetResult {
  ok: boolean
  cleared: number
}

/** A generic typed API key (a second credential type, sealed like a DB user). */
export interface ApiKey {
  id: number
  sub: string
  name: string
  /** Key kind/provider, e.g. `tidbcloud` / `openai` / `generic`. */
  kind: string
  /** Optional public key id (e.g. a cloud public key / access key id). */
  key_id: string
  description: string
  /** False when a passphrase reset cleared the secret; it needs re-registering. */
  has_secret: boolean
}

export interface ApiKeyCreatePayload {
  name: string
  kind: string
  key_id: string
  description: string
  /** The API key / secret to seal. */
  secret: string
  /** base64-encoded `K_user`, derived from the master passphrase in the browser. */
  k_user: string
}

export interface ApiKeyUpdatePayload {
  name?: string
  /** AAD-bound; changing it requires re-entering `secret`. */
  kind?: string
  key_id?: string
  description?: string
  /** Set to rotate the sealed secret (requires `k_user`). */
  secret?: string
  /** Required only when `secret` is set. */
  k_user?: string
}

// -- Private endpoints (AWS PrivateLink) --------------------------------------

export interface PrivateEndpoint {
  id: number
  display_name: string
  cluster_type: string
  service_name: string
  state: string
  vpce_id: string | null
  private_dns_names: string[]
  az_count: number | null
  error_message: string | null
  kind: string
  used_by: number
  requested_at: string | null
  ready_at: string | null
}

export interface PrivateEndpointCreatePayload {
  display_name: string
  cluster_type: string
  service_name: string
}

export interface PrivateEndpointOptions {
  region: string
  plan: string
  limit: number
  used: number
  allowed_cluster_types: string[]
  shared_starter: { id: number; private_dns_names: string[] } | null
}
