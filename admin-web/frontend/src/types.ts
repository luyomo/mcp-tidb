export interface Connection {
  id: number
  sub: string
  db_name: string
  db_type: string
  endpoint: string
  port: number
  description: string | null
}

export interface ConnectionUser {
  id: number
  pt_id: number
  user_name: string
  description: string | null
  masked_credentials: string
}

export interface ConnectionPayload {
  db_name: string
  db_type: string
  endpoint: string
  port: number
  description: string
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
  expires_in: number | null
}
