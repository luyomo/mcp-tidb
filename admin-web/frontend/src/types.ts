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
}

export interface ConnectionUserPayload {
  user_name: string
  password: string
  description: string
}

export interface ConnectionUserUpdatePayload {
  user_name?: string
  password?: string
  description?: string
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
