import type {
  Connection,
  ConnectionCreatePayload,
  ConnectionPayload,
  ConnectionTestPayload,
  ConnectionTestResult,
  ConnectionUser,
  ConnectionUserPayload,
  ConnectionUserUpdatePayload,
} from '../types'

// In dev, Vite proxies /api to the backend (see vite.config.ts), so the base
// stays empty. Set VITE_API_BASE_URL to point at a different origin in prod.
const BASE = import.meta.env.VITE_API_BASE_URL ?? ''

export class ApiError extends Error {
  readonly status: number

  constructor(status: number, message: string) {
    super(message)
    this.name = 'ApiError'
    this.status = status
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
    return undefined as T
  }
  const text = await response.text()
  const body = text ? JSON.parse(text) : null
  if (!response.ok) {
    const detail = body?.detail ?? body?.message
    throw new ApiError(
      response.status,
      typeof detail === 'string' ? detail : response.statusText,
    )
  }
  return body as T
}

export const api = {
  me: (token: string) => request<{ sub: string }>(token, '/api/me'),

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
}
