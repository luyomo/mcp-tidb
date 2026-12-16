import { useCallback, useEffect, useMemo, useState } from 'react'
import { useAuth } from 'react-oidc-context'
import { api } from '../api/client'
import { rememberReturnTo } from '../auth/config'
import { retryAfterFreshAuth, useApiErrorHandler } from '../auth/mfa'
import { deriveKUser } from '../crypto/kdf'
import type { KeyInfo } from '../types'
import { SecretInput } from '../components/SecretInput'
import {
  AlertTriangle,
  Database,
  Eye,
  EyeOff,
  Key,
  Refresh,
  ShieldCheck,
  Unlock,
} from '../components/icons'

/** Unlock TTL choices; `forever` maps to `0` seconds (no time-based auto-lock). */
const TTL_OPTIONS: { value: string; label: string }[] = [
  { value: '300', label: '5 minutes' },
  { value: '3600', label: '1 hour' },
  { value: '86400', label: '1 day' },
  { value: 'forever', label: 'Until service restart' },
]

type TtlValue = '300' | '3600' | '86400' | 'forever'

function formatDuration(seconds: number): string {
  if (seconds >= 86400) return `${Math.round(seconds / 86400)} day(s)`
  if (seconds >= 3600) return `${Math.round(seconds / 3600)} hour(s)`
  if (seconds >= 60) return `${Math.round(seconds / 60)} minute(s)`
  return `${seconds}s`
}

/** Parse the `user_ids=1,2,3` hint carried by the MCP server's approval link. */
function parseUserIds(): number[] {
  const raw = new URLSearchParams(window.location.search).get('user_ids')
  if (!raw) return []
  return raw
    .split(',')
    .map((value) => Number(value.trim()))
    .filter((id) => Number.isInteger(id) && id > 0)
}

/** Parse the `ttl=<seconds>` hint, mapped onto a known TTL option. */
function parseTtl(): TtlValue {
  const seconds = Number(new URLSearchParams(window.location.search).get('ttl'))
  if (seconds === 300 || seconds === 3600 || seconds === 86400) {
    return String(seconds) as TtlValue
  }
  return 'forever'
}

interface Props {
  /** Leave the approval flow and continue to the regular admin page. */
  onDone: () => void
}

/**
 * Standalone approval view opened from the MCP client's unlock link
 * (`/?unlock=1&user_ids=...&ttl=...`). It reuses the normal Keycloak login and
 * client-side passphrase derivation, then unlocks the requested credentials so
 * the MCP server can use them — without the user leaving the MCP client.
 */
export function UnlockApprovalPage({ onDone }: Props) {
  const { user, signinRedirect } = useAuth()
  const token = user?.access_token ?? ''
  const requestedIds = useMemo(parseUserIds, [])

  const [keys, setKeys] = useState<KeyInfo[]>([])
  const [available, setAvailable] = useState(true)
  const [unavailableReason, setUnavailableReason] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [selected, setSelected] = useState<Set<number>>(new Set())
  const [passphrase, setPassphrase] = useState('')
  const [showPass, setShowPass] = useState(false)
  const [ttl, setTtl] = useState<TtlValue>(parseTtl)
  const [result, setResult] = useState<{ count: number; expiresIn: number | null } | null>(
    null,
  )

  const onUnauthorized = useCallback(() => {
    rememberReturnTo()
    void signinRedirect()
  }, [signinRedirect])

  const { handleError, needsSignIn, signInAgain } = useApiErrorHandler(
    onUnauthorized,
    setError,
  )
  const reauthenticate = useCallback(async () => {
    // A popup opened here (after Argon2 derivation + a failed API call) is
    // outside the original click's user activation, so browsers block it. Use a
    // full-page redirect with max_age=0 to force a fresh interactive login;
    // rememberReturnTo() keeps the approval deep link, and the user resubmits.
    rememberReturnTo()
    await signinRedirect({ extraQueryParams: { max_age: '0' } })
    return ''
  }, [signinRedirect])

  const load = useCallback(async () => {
    if (!token) return
    setLoading(true)
    setError(null)
    try {
      const data = await api.listKeys(token)
      setKeys(data.keys)
      setAvailable(data.unlock_available)
      setUnavailableReason(data.unlock_message ?? null)
      setSelected((prev) => {
        if (prev.size) return prev
        const owned = new Set(data.keys.map((key) => key.user_id))
        const requested = requestedIds.filter((id) => owned.has(id))
        if (requested.length) return new Set(requested)
        // No usable hint: default to every credential that is currently locked.
        return new Set(
          data.keys.filter((key) => !key.unlocked).map((key) => key.user_id),
        )
      })
    } catch (err) {
      handleError(err)
    } finally {
      setLoading(false)
    }
  }, [token, requestedIds, handleError])

  useEffect(() => {
    void load()
  }, [load])

  const selectedIds = useMemo(() => [...selected], [selected])
  const missingRequested =
    requestedIds.length > 0 &&
    !loading &&
    !requestedIds.some((id) => keys.some((key) => key.user_id === id))

  const toggle = (id: number) => {
    setSelected((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const approve = async () => {
    if (!selectedIds.length || !passphrase) return
    setBusy(true)
    setError(null)
    try {
      const { argon2_salt } = await api.argon2Salt(token)
      const k_user = await deriveKUser(passphrase, argon2_salt)
      const ttlSeconds = ttl === 'forever' ? 0 : Number(ttl)
      const unlock = await retryAfterFreshAuth(
        token,
        (freshToken) =>
          api.unlock(freshToken, k_user, selectedIds, ttlSeconds),
        reauthenticate,
      )
      setPassphrase('')
      if (unlock.ok) {
        setResult({
          count: unlock.credentials ?? selectedIds.length,
          expiresIn: unlock.expires_in,
        })
      } else {
        setError(unlock.message ?? 'Unlock failed')
      }
    } catch (err) {
      handleError(err)
    } finally {
      setBusy(false)
    }
  }

  if (result) {
    return (
      <div className="centered">
        <div className="card" style={{ maxWidth: 560, width: '100%' }}>
          <div className="card-head">
            <div className="meta">
              <ShieldCheck width={18} height={18} style={{ color: 'var(--ok, #3fb950)' }} />
              <h3>Access approved</h3>
            </div>
          </div>
          <p>
            Unlocked {result.count} credential(s)
            {result.expiresIn
              ? ` — valid for ${formatDuration(result.expiresIn)}`
              : ' — no expiry'}
            . You can close this tab and retry the operation in your MCP client.
          </p>
          <div className="unlock-actions">
            <button className="primary" onClick={onDone}>
              Go to admin
            </button>
          </div>
        </div>
      </div>
    )
  }

  return (
    <div className="centered">
      <div className="card" style={{ maxWidth: 640, width: '100%', textAlign: 'left' }}>
        <div className="card-head">
          <div className="meta">
            <Key width={17} height={17} style={{ color: 'var(--accent)' }} />
            <h3>Approve database access</h3>
          </div>
          <div className="actions">
            <button onClick={() => void load()} disabled={loading || busy}>
              <Refresh width={14} height={14} /> Refresh
            </button>
          </div>
        </div>

        <p className="muted">
          Your MCP client requested access to the locked credential(s) below. Enter
          your master passphrase to approve the unlock. If your MFA verification has
          expired you will be asked to sign in with a one-time code again.
        </p>

        {!available && (
          <div className="warning">
            <AlertTriangle width={16} height={16} className="warn-icon" />
            <span>
              {unavailableReason
                ? `${unavailableReason} The unlock state below may be stale.`
                : 'The MCP server could not be reached, so the unlock state below may be stale.'}
            </span>
          </div>
        )}

        {missingRequested && (
          <div className="warning">
            <AlertTriangle width={16} height={16} className="warn-icon" />
            <span>
              The requested credential(s) are not registered to your account. Pick the
              keys to approve below.
            </span>
          </div>
        )}

        {error && (
          <p className="error">
            {error}
            {needsSignIn && (
              <button type="button" className="ghost" onClick={signInAgain}>
                Sign in again
              </button>
            )}
          </p>
        )}

        {loading ? (
          <p className="muted">Loading…</p>
        ) : (
          <table className="table">
            <thead>
              <tr>
                <th className="checkbox-cell" />
                <th>Key</th>
                <th>Cluster</th>
                <th>Status</th>
              </tr>
            </thead>
            <tbody>
              {keys.map((key) => (
                <tr key={key.user_id}>
                  <td className="checkbox-cell">
                    <input
                      type="checkbox"
                      checked={selected.has(key.user_id)}
                      onChange={() => toggle(key.user_id)}
                      aria-label={`Approve key ${key.user_id}`}
                    />
                  </td>
                  <td>
                    <span className="badge">#{key.user_id}</span>{' '}
                    <span className="mono">{key.user_name}</span>
                  </td>
                  <td>
                    <div className="conn-cell">
                      <span className="conn-cell-name">
                        <Database width={13} height={13} />
                        {key.cluster_name || `#${key.pt_id}`}
                        <span className="badge type">{key.db_type}</span>
                      </span>
                      <span className="conn-cell-endpoint mono">
                        {key.db_name} · {key.endpoint}:{key.port}
                      </span>
                    </div>
                  </td>
                  <td>
                    {key.unlocked ? (
                      <span className="pill ok">Unlocked</span>
                    ) : (
                      <span className="pill">Locked</span>
                    )}
                  </td>
                </tr>
              ))}
              {keys.length === 0 && (
                <tr>
                  <td colSpan={4} className="muted">
                    No credentials registered to your account yet.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        )}

        <div className="unlock-actions">
          <label className="field grow">
            <span>Master passphrase</span>
            <div className="input-with-icon password-wrap">
              <span className="left-icon">
                <Key width={14} height={14} />
              </span>
              <SecretInput
                type={showPass ? 'text' : 'password'}
                value={passphrase}
                autoFocus
                placeholder="Client-side encryption passphrase"
                onChange={(e) => setPassphrase(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') void approve()
                }}
              />
              <button
                type="button"
                className="toggle-visibility"
                onClick={() => setShowPass((s) => !s)}
                tabIndex={-1}
                aria-label={showPass ? 'Hide passphrase' : 'Show passphrase'}
              >
                {showPass ? (
                  <EyeOff width={15} height={15} />
                ) : (
                  <Eye width={15} height={15} />
                )}
              </button>
            </div>
          </label>
          <label className="field">
            <span>Auto-lock after</span>
            <select
              value={ttl}
              onChange={(e) => setTtl(e.target.value as TtlValue)}
              disabled={busy}
              title="How long the unlocked credentials stay in the MCP server's memory"
            >
              {TTL_OPTIONS.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </label>
          <button
            className="primary"
            onClick={() => void approve()}
            disabled={busy || !available || !selectedIds.length || !passphrase}
          >
            <Unlock width={14} height={14} />{' '}
            {busy ? 'Approving…' : `Approve (${selectedIds.length})`}
          </button>
        </div>
      </div>
    </div>
  )
}
