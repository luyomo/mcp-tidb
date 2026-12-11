import { useCallback, useEffect, useMemo, useState } from 'react'
import { api, ApiError } from '../api/client'
import { deriveKUser } from '../crypto/kdf'
import type { KeyInfo } from '../types'
import { SecretInput } from './SecretInput'
import {
  AlertTriangle,
  Database,
  Eye,
  EyeOff,
  Key,
  Lock,
  Refresh,
  Unlock,
  X,
} from './icons'

interface Props {
  token: string
  onUnauthorized: () => void
}

interface Notice {
  ok: boolean
  text: string
}

/** Unlock TTL choices; `forever` maps to `0` seconds (no time-based auto-lock,
 * i.e. the key is kept until the MCP server restarts, which drops all cached
 * keys). */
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

export function UnlockPanel({ token, onUnauthorized }: Props) {
  const [keys, setKeys] = useState<KeyInfo[]>([])
  const [available, setAvailable] = useState(true)
  const [loading, setLoading] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<Notice | null>(null)
  const [selected, setSelected] = useState<Set<number>>(new Set())
  const [passphrase, setPassphrase] = useState('')
  const [showPass, setShowPass] = useState(false)
  const [ttl, setTtl] = useState<TtlValue>('forever')

  const handleError = useCallback(
    (err: unknown) => {
      if (err instanceof ApiError && err.status === 401) {
        onUnauthorized()
        return
      }
      setError(err instanceof Error ? err.message : String(err))
    },
    [onUnauthorized],
  )

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const result = await api.listKeys(token)
      setKeys(result.keys)
      setAvailable(result.unlock_available)
      setSelected((prev) => {
        const ids = new Set(result.keys.map((key) => key.user_id))
        return new Set([...prev].filter((id) => ids.has(id)))
      })
    } catch (err) {
      handleError(err)
    } finally {
      setLoading(false)
    }
  }, [token, handleError])

  useEffect(() => {
    void load()
  }, [load])

  const unlockedCount = keys.filter((key) => key.unlocked).length
  const allSelected = keys.length > 0 && selected.size === keys.length
  const selectedIds = useMemo(() => [...selected], [selected])

  const toggle = (id: number) => {
    setSelected((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const toggleAll = () => {
    setSelected(allSelected ? new Set() : new Set(keys.map((key) => key.user_id)))
  }

  const runUnlock = async () => {
    if (!selectedIds.length || !passphrase) return
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      const { argon2_salt } = await api.argon2Salt(token)
      const k_user = await deriveKUser(passphrase, argon2_salt)
      const ttlSeconds = ttl === 'forever' ? 0 : Number(ttl)
      const result = await api.unlock(token, k_user, selectedIds, ttlSeconds)
      setPassphrase('')
      if (result.ok) {
        const validity = result.expires_in
          ? ` — valid for ${formatDuration(result.expires_in)}`
          : ' — no expiry'
        setNotice({
          ok: true,
          text: `Unlocked ${result.credentials ?? selectedIds.length} credential(s)${validity}`,
        })
        await load()
      } else {
        setNotice({ ok: false, text: result.message ?? 'Unlock failed' })
      }
    } catch (err) {
      handleError(err)
    } finally {
      setBusy(false)
    }
  }

  const runLock = async (ids: number[]) => {
    if (!ids.length) return
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      const result = await api.lock(token, ids)
      if (result.ok) {
        setNotice({
          ok: true,
          text: `Locked ${result.locked ?? ids.length} credential(s)`,
        })
        setSelected((prev) => new Set([...prev].filter((id) => !ids.includes(id))))
        await load()
      } else {
        setNotice({ ok: false, text: result.message ?? 'Lock failed' })
      }
    } catch (err) {
      handleError(err)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="card unlock-panel">
      <div className="card-head">
        <div className="meta">
          <Key width={17} height={17} style={{ color: 'var(--accent)' }} />
          <h3>Keys &amp; unlock</h3>
          <span className="badge count">{keys.length}</span>
        </div>
        <div className="actions">
          <span className="pill">
            {unlockedCount} unlocked
          </span>
          <button onClick={() => void load()} disabled={loading || busy}>
            <Refresh width={14} height={14} /> Refresh
          </button>
        </div>
      </div>

      {!available && (
        <div className="warning">
          <AlertTriangle width={16} height={16} className="warn-icon" />
          <span>
            The MCP server could not be reached, so the unlock state below may be
            stale. Keys are still listed.
          </span>
        </div>
      )}

      {error && <p className="error">{error}</p>}

      {notice && (
        <div className={notice.ok ? 'banner' : 'banner error'}>
          <span className="dot" />
          <span className="text">{notice.text}</span>
          <span className="meta">
            <button
              className="icon-btn"
              onClick={() => setNotice(null)}
              aria-label="Dismiss"
            >
              <X width={14} height={14} />
            </button>
          </span>
        </div>
      )}

      {loading ? (
        <p className="muted">Loading…</p>
      ) : (
        <table className="table">
          <thead>
            <tr>
              <th className="checkbox-cell">
                <input
                  type="checkbox"
                  checked={allSelected}
                  onChange={toggleAll}
                  aria-label="Select all keys"
                />
              </th>
              <th>Key</th>
              <th>Database connection</th>
              <th>Status</th>
              <th className="right">Actions</th>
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
                    aria-label={`Select key ${key.user_id}`}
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
                      {key.db_name}
                      <span className="badge type">{key.db_type}</span>
                    </span>
                    <span className="conn-cell-endpoint mono">
                      {key.endpoint}:{key.port}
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
                <td className="right nowrap">
                  <button
                    onClick={() => void runLock([key.user_id])}
                    disabled={busy || !key.unlocked || !available}
                    title="Remove this credential from the MCP server's memory"
                  >
                    <Lock width={13} height={13} /> Lock
                  </button>
                </td>
              </tr>
            ))}
            {keys.length === 0 && (
              <tr>
                <td colSpan={5} className="muted">
                  No keys yet. Create a connection and add a database user first.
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
              placeholder="Client-side encryption passphrase"
              onChange={(e) => setPassphrase(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') void runUnlock()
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
          onClick={() => void runUnlock()}
          disabled={busy || !available || !selectedIds.length || !passphrase}
        >
          <Unlock width={14} height={14} />{' '}
          {busy ? 'Working…' : `Unlock selected (${selectedIds.length})`}
        </button>
        <button
          onClick={() => void runLock(selectedIds)}
          disabled={busy || !available || !selectedIds.length}
          title="Remove the selected credentials from the MCP server's memory"
        >
          <Lock width={14} height={14} /> Lock selected ({selectedIds.length})
        </button>
      </div>
    </div>
  )
}
