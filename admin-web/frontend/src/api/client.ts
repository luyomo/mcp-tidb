import type {
  ApiKey,
  ApiKeyCreatePayload,
  ApiKeyUpdatePayload,
  Connection,
  ConnectionCreatePayload,
  ConnectionPayload,
  ConnectionTestPayload,
  ConnectionTestResult,
  ConnectionUser,
  ConnectionUserPayload,
  ConnectionUserUpdatePayload,
  KeysResult,
  LockResult,
  PassphraseChangeResult,
  PassphraseResetResult,
  PassphraseVerifyResult,
  PrivateEndpoint,
  PrivateEndpointCreatePayload,
  PrivateEndpointOptions,
  UnlockResult,
} from '../types'

// In dev, Vite proxies /api to the backend (see vite.config.ts), so the base
// stays empty. Set VITE_API_BASE_URL to point at a different origin in prod.
const BASE = import.meta.env.VITE_API_BASE_URL ?? ''

export class ApiError extends Error {
  readonly status: number
  /** Machine-readable error code (e.g. ``mfa_required``), when provided. */
  readonly code?: string

  constructor(status: number, message: string, code?: string) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.code = code
  }
}

/**
 * Guards the SPA against a login redirect loop (R25).
 *
 * A permanent 401 (e.g. the Keycloak client lacks the ``tidb-mcp-unlock``
 * audience mapper) used to bounce the user through Keycloak every few seconds
 * with no message.  We allow at most one redirect per tab session and then
 * surface the reason.  sessionStorage survives the redirect round-trip, and any
 * successful response clears the flag so a later genuine expiry still
 * re-authenticates.
 */
const UNAUTHORIZED_REDIRECT_KEY = 'mcp-admin:401-redirect'

/** Whether the token was already rejected once and a redirect was triggered. */
export function hasRedirectedAfterUnauthorized(): boolean {
  try {
    return window.sessionStorage.getItem(UNAUTHORIZED_REDIRECT_KEY) === '1'
  } catch {
    return false
  }
}

/** Remember that we already sent the user to Keycloak for a rejected token. */
export function markRedirectedAfterUnauthorized(): void {
  try {
    window.sessionStorage.setItem(UNAUTHORIZED_REDIRECT_KEY, '1')
  } catch {
    /* sessionStorage unavailable (e.g. private mode) - best effort */
  }
}

/** Clear the guard once a request succeeds, so later expiries can redirect. */
export function clearUnauthorizedRedirectGuard(): void {
  try {
    window.sessionStorage.removeItem(UNAUTHORIZED_REDIRECT_KEY)
  } catch {
    /* ignore */
  }
}

async function request<T>(
  token: string,
  path: string,
  init: RequestInit = {},
): Promise<T> {
  const response = await fetch(`${BASE}${path}`, {
    ...init,
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${token}`,
      ...(init.headers ?? {}),
    },
  })
  if (response.status === 204) {
    clearUnauthorizedRedirectGuard()
    return undefined as T
  }
  const text = await response.text()
  // A failed request can carry a non-JSON body (e.g. a plain-text 500 from the
  // ASGI server); parse defensively so we surface the body instead of throwing
  // "Unexpected token ... is not valid JSON".
  let body: any = null
  if (text) {
    try {
      body = JSON.parse(text)
    } catch {
      body = null
    }
  }
  if (!response.ok) {
    const detail = body?.detail
    const code =
      typeof detail === 'object' && detail !== null
        ? (detail.code ?? body?.code)
        : body?.code
    const message =
      typeof detail === 'string'
        ? detail
        : (typeof detail === 'object' && detail !== null ? detail.message : null) ??
          (text || response.statusText)
    throw new ApiError(response.status, message, code)
  }
  clearUnauthorizedRedirectGuard()
  return body as T
}

export const api = {
  me: (token: string) => request<{ sub: string }>(token, '/api/me'),

  getConfig: (token: string) =>
    request<{ region: string; private_endpoints_enabled: boolean }>(
      token,
      '/api/config',
    ),

  argon2Salt: (token: string) =>
    request<{ argon2_salt: string }>(token, '/api/argon2-salt'),

  verifyPassphrase: (token: string, kUser: string) =>
    request<PassphraseVerifyResult>(token, '/api/verify-passphrase', {
      method: 'POST',
      body: JSON.stringify({ k_user: kUser }),
    }),

  listConnections: (token: string) =>
    request<Connection[]>(token, '/api/connections'),

  getConnection: (token: string, id: number) =>
    request<Connection>(token, `/api/connections/${id}`),

  createConnection: (token: string, payload: ConnectionCreatePayload) =>
    request<Connection>(token, '/api/connections', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  updateConnection: (token: string, id: number, payload: ConnectionPayload) =>
    request<Connection>(token, `/api/connections/${id}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),

  deleteConnection: (token: string, id: number) =>
    request<void>(token, `/api/connections/${id}`, { method: 'DELETE' }),

  listUsers: (token: string, id: number) =>
    request<ConnectionUser[]>(token, `/api/connections/${id}/users`),

  addUser: (token: string, id: number, payload: ConnectionUserPayload) =>
    request<ConnectionUser>(token, `/api/connections/${id}/users`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  updateUser: (token: string, id: number, payload: ConnectionUserUpdatePayload) =>
    request<ConnectionUser>(token, `/api/users/${id}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),

  deleteUser: (token: string, id: number) =>
    request<void>(token, `/api/users/${id}`, { method: 'DELETE' }),

  testConnection: (token: string, payload: ConnectionTestPayload) =>
    request<ConnectionTestResult>(token, '/api/connections/test', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  testSavedConnection: (token: string, id: number, kUser: string) =>
    request<ConnectionTestResult>(token, `/api/connections/${id}/test`, {
      method: 'POST',
      body: JSON.stringify({ k_user: kUser }),
    }),

  unlock: (token: string, kUser: string, userIds?: number[], ttlSeconds?: number) =>
    request<UnlockResult>(token, '/api/unlock', {
      method: 'POST',
      body: JSON.stringify({
        k_user: kUser,
        user_ids: userIds ?? null,
        ttl_seconds: ttlSeconds ?? null,
      }),
    }),

  lock: (token: string, userIds?: number[]) =>
    request<LockResult>(token, '/api/lock', {
      method: 'POST',
      body: JSON.stringify({ user_ids: userIds ?? null }),
    }),

  listKeys: (token: string, includePending = false) =>
    request<KeysResult>(
      token,
      `/api/keys${includePending ? '?include_pending=true' : ''}`,
    ),

  changePassphrase: (token: string, oldKUser: string, newKUser: string) =>
    request<PassphraseChangeResult>(token, '/api/passphrase/change', {
      method: 'POST',
      body: JSON.stringify({ old_k_user: oldKUser, new_k_user: newKUser }),
    }),

  resetPassphrase: (token: string) =>
    request<PassphraseResetResult>(token, '/api/passphrase/reset', {
      method: 'POST',
    }),

  listApiKeys: (token: string, includePending = false) =>
    request<ApiKey[]>(
      token,
      `/api/api-keys${includePending ? '?include_pending=true' : ''}`,
    ),

  getApiKey: (token: string, id: number) =>
    request<ApiKey>(token, `/api/api-keys/${id}`),

  createApiKey: (token: string, payload: ApiKeyCreatePayload) =>
    request<ApiKey>(token, '/api/api-keys', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  updateApiKey: (token: string, id: number, payload: ApiKeyUpdatePayload) =>
    request<ApiKey>(token, `/api/api-keys/${id}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),

  deleteApiKey: (token: string, id: number) =>
    request<void>(token, `/api/api-keys/${id}`, { method: 'DELETE' }),

  // -- private endpoints ---------------------------------------------------

  listPrivateEndpoints: (token: string) =>
    request<PrivateEndpoint[]>(token, '/api/private-endpoints'),

  getPrivateEndpointOptions: (token: string) =>
    request<PrivateEndpointOptions>(token, '/api/private-endpoints/options'),

  createPrivateEndpoint: (
    token: string,
    payload: PrivateEndpointCreatePayload,
  ) =>
    request<PrivateEndpoint>(token, '/api/private-endpoints', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  getPrivateEndpoint: (token: string, id: number) =>
    request<PrivateEndpoint>(token, `/api/private-endpoints/${id}`),

  deletePrivateEndpoint: (token: string, id: number) =>
    request<void>(token, `/api/private-endpoints/${id}`, { method: 'DELETE' }),
}
