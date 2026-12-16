import { useCallback, useMemo, useState } from 'react'
import { useAuth } from 'react-oidc-context'
import {
  ApiError,
  clearUnauthorizedRedirectGuard,
  hasRedirectedAfterUnauthorized,
  markRedirectedAfterUnauthorized,
} from '../api/client'
import { rememberReturnTo } from './config'

/** `amr` values that count as a second factor (mirrors the backend default). */
const MFA_AMR = (import.meta.env.VITE_OIDC_MFA_AMR ?? 'otp')
  .split(',')
  .map((value) => value.trim())
  .filter(Boolean)

/** Backend error code returned when a token lacks the MFA (`amr`) assertion. */
const MFA_REQUIRED_CODE = 'mfa_required'
const AUTH_TOO_OLD_CODE = 'auth_too_old'

/** Backend 401 code returned when the token's `aud` does not match (R25). */
const INVALID_AUDIENCE_CODE = 'invalid_audience'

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
 * Drop the stale session and send the user through Keycloak once more (R30).
 *
 * The R25 guard allows at most one redirect per tab session, so after the
 * operator fixes the audience mapper the tab keeps the rejected token and can
 * only show the hint. Clearing the guard and signing out first makes the next
 * redirect fetch a genuinely new token instead of reusing the cached one.
 */
export function useSignInAgain(): () => void {
  const { removeUser, signinRedirect } = useAuth()
  return useCallback(() => {
    clearUnauthorizedRedirectGuard()
    rememberReturnTo()
    void removeUser().then(() => signinRedirect())
  }, [removeUser, signinRedirect])
}

/**
 * Shown when a freshly obtained token is still rejected with 401 (R25): a
 * permanent misconfiguration rather than an expired session.
 */
const INVALID_AUDIENCE_HINT =
  'Sign-in succeeded but the admin API rejected the token audience. In Keycloak, ' +
  'give the mcp-admin-web client an Audience mapper for tidb-mcp-unlock and turn ' +
  'it on for the access token.'

/** The message to show when a 401 persists after a fresh interactive sign-in. */
function unauthorizedHint(err: unknown): string {
  if (err instanceof ApiError && err.code === INVALID_AUDIENCE_CODE) {
    return INVALID_AUDIENCE_HINT
  }
  const detail = err instanceof Error ? err.message : String(err)
  return `Sign-in succeeded but the admin API still rejected the token (${detail}).`
}

/**
 * Apply the one-redirect-per-session guard to a raw 401 (R25/R30).
 *
 * Returns the message to display when a redirect was already attempted (the
 * caller should show it, not redirect again), or `null` when the guard allowed
 * this 401 to trigger the redirect. Shared by the hook below and by the chat
 * stream (which handles raw `Response`s, not `ApiError`s).
 */
export function guardUnauthorized(
  err: unknown,
  onUnauthorized: () => void,
): string | null {
  if (hasRedirectedAfterUnauthorized()) return unauthorizedHint(err)
  markRedirectedAfterUnauthorized()
  onUnauthorized()
  return null
}

/** What {@link useApiErrorHandler} returns: the handler plus its re-auth action. */
export interface ApiErrorHandler {
  /** Feed every caught admin-API error here. */
  handleError: (err: unknown) => void
  /** True once a persistent 401 was seen, i.e. the "sign in again" hint shows. */
  needsSignIn: boolean
  /** Clear the guard + stale session and redirect for a genuinely new token. */
  signInAgain: () => void
}

/**
 * Shared error handler for the MFA-gated admin calls.
 *
 * - HTTP 401 → the token/session was rejected. Redirect to Keycloak at most once
 *   per tab session; a second 401 right after a fresh sign-in is permanent
 *   (wrong audience/issuer), so stop and explain instead of looping (R25), and
 *   expose a "sign in again" action that clears the guard for the next try (R30).
 * - HTTP 403 `mfa_required` → the session is still alive but the silently
 *   renewed token lost its MFA assertion: force a Keycloak step-up so the user
 *   verifies the second factor once more, instead of dead-ending on the error.
 * - otherwise → surface the message.
 */
export function useApiErrorHandler(
  onUnauthorized: () => void,
  setError: (message: string) => void,
): ApiErrorHandler {
  const stepUp = useMfaStepUp()
  const signInAgain = useSignInAgain()
  const [needsSignIn, setNeedsSignIn] = useState(false)
  const handleError = useCallback(
    (err: unknown) => {
      if (err instanceof ApiError && err.status === 401) {
        const message = guardUnauthorized(err, onUnauthorized)
        if (message) {
          setNeedsSignIn(true)
          setError(message)
        }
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
  return { handleError, needsSignIn, signInAgain }
}
