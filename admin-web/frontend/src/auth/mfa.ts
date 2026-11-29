import { useMemo } from 'react'
import { useAuth } from 'react-oidc-context'

/** `amr` values that count as a second factor (mirrors the backend default). */
const MFA_AMR = (import.meta.env.VITE_OIDC_MFA_AMR ?? 'otp')
  .split(',')
  .map((value) => value.trim())
  .filter(Boolean)

/** Decode a JWT payload (the middle segment) without verifying it. */
function decodeJwtPayload(token: string | undefined): Record<string, unknown> {
  if (!token) return {}
  const segment = token.split('.')[1]
  if (!segment) return {}
  try {
    const normalized = segment.replace(/-/g, '+').replace(/_/g, '/')
    const padded = normalized.padEnd(
      normalized.length + ((4 - (normalized.length % 4)) % 4),
      '=',
    )
    return JSON.parse(atob(padded)) as Record<string, unknown>
  } catch {
    return {}
  }
}

/** Whether the token carries an MFA assertion in its `amr` claim. */
export function tokenSatisfiesMfa(payload: Record<string, unknown>): boolean {
  const amr = Array.isArray(payload.amr) ? payload.amr : []
  return amr.some((method) => MFA_AMR.includes(String(method)))
}

/**
 * Whether the current session is MFA-verified.
 *
 * MFA is enforced at login (every login requires OTP), so this is just a
 * display hint — the backend is the authoritative gatekeeper.
 */
export function useMfaVerified(): boolean {
  const auth = useAuth()
  const payload = useMemo(
    () => decodeJwtPayload(auth.user?.access_token),
    [auth.user],
  )
  return useMemo(() => tokenSatisfiesMfa(payload), [payload])
}
