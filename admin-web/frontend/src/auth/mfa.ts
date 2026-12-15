import { useCallback, useMemo } from 'react'
import { useAuth } from 'react-oidc-context'
import { ApiError } from '../api/client'
import { rememberReturnTo } from './config'

/** `amr` values that count as a second factor (mirrors the backend default). */
const MFA_AMR = (import.meta.env.VITE_OIDC_MFA_AMR ?? 'otp')
  .split(',')
  .map((value) => value.trim())
  .filter(Boolean)

/** Backend error code returned when a token lacks the MFA (`amr`) assertion. */
const MFA_REQUIRED_CODE = 'mfa_required'
const AUTH_TOO_OLD_CODE = 'auth_too_old'

/** Retry one sensitive API request after a fresh interactive login. */
export async function retryAfterFreshAuth<T>(
  token: string,
  operation: (accessToken: string) => Promise<T>,
  reauthenticate: () => Promise<string>,
): Promise<T> {
  try {
    return await operation(token)
  } catch (error) {
    if (!(error instanceof ApiError) || error.code !== AUTH_TOO_OLD_CODE) {
      throw error
    }
    const freshToken = await reauthenticate()
    if (!freshToken) throw error
    return operation(freshToken)
  }
}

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

/**
 * Send the user back through Keycloak to restore the MFA assertion.
 *
 * `prompt=login` is required: the SSO session is still valid, so a plain
 * redirect would be served silently without re-checking the second factor and
 * the fresh token would again lack the `amr` claim.
 */
function useMfaStepUp(): () => void {
  const { signinRedirect } = useAuth()
  return useCallback(() => {
    rememberReturnTo()
    void signinRedirect({ prompt: 'login' })
  }, [signinRedirect])
}

/**
 * Shared error handler for the MFA-gated admin calls.
 *
 * - HTTP 401 → the token/session expired: sign the user in again.
 * - HTTP 403 `mfa_required` → the session is still alive but the silently
 *   renewed token lost its MFA assertion: force a Keycloak step-up so the user
 *   verifies the second factor once more, instead of dead-ending on the error.
 * - otherwise → surface the message.
 */
export function useApiErrorHandler(
  onUnauthorized: () => void,
  setError: (message: string) => void,
): (err: unknown) => void {
  const stepUp = useMfaStepUp()
  return useCallback(
    (err: unknown) => {
      if (err instanceof ApiError && err.status === 401) {
        onUnauthorized()
        return
      }
      if (err instanceof ApiError && err.code === MFA_REQUIRED_CODE) {
        setError('Your MFA verification expired. Redirecting to re-verify…')
        stepUp()
        return
      }
      setError(err instanceof Error ? err.message : String(err))
    },
    [onUnauthorized, stepUp, setError],
  )
}
