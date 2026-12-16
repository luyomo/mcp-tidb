import { useCallback, useEffect, useState } from 'react'
import { api, ApiError } from '../api/client'
import { useApiErrorHandler, useMfaVerified } from '../auth/mfa'
import { deriveKUser } from '../crypto/kdf'
import type { KeyInfo } from '../types'
import { SecretInput } from './SecretInput'
import {
  AlertTriangle,
  Database,
  Eye,
  EyeOff,
  Key,
  Refresh,
  Save,
  ShieldCheck,
  X,
  Zap,
} from './icons'

interface Props {
  token: string
  onUnauthorized: () => void
}

interface Notice {
  ok: boolean
  text: string
}

const emptyChange = { current: '', next: '', confirm: '' }

/** Shown when the passphrase entered for a credential differs from the one
 * already used to encrypt earlier credentials in this reset. */
const PASSPHRASE_MISMATCH =
  'This passphrase is different from the one used for the credentials you ' +
  'already saved. Use the same master passphrase, or reset again to start over.'

/**
 * Master-passphrase management: rotate it (when the current one is known) or
 * reset it after it was forgotten, then re-register the cleared credentials
 * one by one (leaving any unset to update later).
 */
export function PassphrasePanel({ token, onUnauthorized }: Props) {
  const mfaVerified = useMfaVerified()
  const [keys, setKeys] = useState<KeyInfo[]>([])
  const [loading, setLoading] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<Notice | null>(null)

  const [change, setChange] = useState(emptyChange)
  const [showChange, setShowChange] = useState(false)

  const [regPassphrase, setRegPassphrase] = useState('')
  const [showRegPass, setShowRegPass] = useState(false)
  const [rowPasswords, setRowPasswords] = useState<Record<number, string>>({})
  const [showRowPass, setShowRowPass] = useState<Record<number, boolean>>({})
  // The passphrase that encrypted the first credential in this reset session; a
  // different one is rejected so a single master passphrase stays consistent.
  const [savedPassphrase, setSavedPassphrase] = useState<string | null>(null)
  // Whether the typed passphrase is known to differ from the master passphrase
  // already in use (checked locally, or against the server check blob after a
  // reload, when the in-memory passphrase is gone).
  const [passMismatch, setPassMismatch] = useState(false)
  const [rowTests, setRowTests] = useState<
    Record<number, { ok: boolean; message: string }>
  >({})

  const { handleError, needsSignIn, signInAgain } = useApiErrorHandler(
    onUnauthorized,
    setError,
  )

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const result = await api.listKeys(token, true)
      setKeys(result.keys)
    } catch (err) {
      handleError(err)
    } finally {
      setLoading(false)
    }
  }, [token, handleError])

  useEffect(() => {
    void load()
  }, [load])

  const pending = keys.filter((key) => !key.has_secret)

  // A master passphrase already protects at least one credential, so the value
  // typed below must match it (not just the first one saved this session).
  const masterSet = keys.some((key) => key.has_secret)

  /**
   * Check the typed passphrase against the master passphrase in use and flag a
   * mismatch. When the passphrase is still known in memory the check is local;
   * after a reload it is verified against the server's stored check blob.
   */
  const validateRegPassphrase = async () => {
    if (!regPassphrase) {
      setPassMismatch(false)
      return
    }
    if (savedPassphrase !== null) {
      setPassMismatch(regPassphrase !== savedPassphrase)
      return
    }
    if (!masterSet) {
      // Nothing sealed yet: the first passphrase becomes the master passphrase.
      setPassMismatch(false)
      return
    }
    try {
      const { argon2_salt } = await api.argon2Salt(token)
      const k_user = await deriveKUser(regPassphrase, argon2_salt)
      const { ok } = await api.verifyPassphrase(token, k_user)
      setPassMismatch(!ok)
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        handleError(err)
        return
      }
      // On any other error leave it to Save, which re-checks the passphrase.
      setPassMismatch(false)
    }
  }

  const runChange = async () => {
    if (!change.current || !change.next) return
    if (change.next !== change.confirm) {
      setError('The new passphrases do not match.')
      return
    }
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      const { argon2_salt } = await api.argon2Salt(token)
      const old_k_user = await deriveKUser(change.current, argon2_salt)
      const new_k_user = await deriveKUser(change.next, argon2_salt)
      const result = await api.changePassphrase(token, old_k_user, new_k_user)
      setChange(emptyChange)
      setNotice({
        ok: true,
        text: `Re-encrypted ${result.credentials} credential(s) under the new passphrase`,
      })
      await load()
    } catch (err) {
      handleError(err)
    } finally {
      setBusy(false)
    }
  }

  const runReset = async () => {
    const confirmed = window.confirm(
      'Reset the master passphrase?\n\n' +
        'This permanently clears every stored credential you own. ' +
        'You will need to re-enter each credential before it can be used ' +
        'again. This cannot be undone.',
    )
    if (!confirmed) return
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      const result = await api.resetPassphrase(token)
      setRegPassphrase('')
      setRowPasswords({})
      setRowTests({})
      setSavedPassphrase(null)
      setPassMismatch(false)
      setNotice({
        ok: true,
        text: `Cleared ${result.cleared} credential(s). Set a new passphrase and re-register them below.`,
      })
      await load()
    } catch (err) {
      handleError(err)
    } finally {
      setBusy(false)
    }
  }

  const testCredential = async (key: KeyInfo) => {
    const password = rowPasswords[key.user_id] ?? ''
    if (!password) return
    setBusy(true)
    setError(null)
    setNotice(null)
    setRowTests((prev) => {
      const next = { ...prev }
      delete next[key.user_id]
      return next
    })
    try {
      const result = await api.testConnection(token, {
        db_name: key.db_name,
        db_type: key.db_type,
        endpoint: key.endpoint,
        port: key.port,
        user_name: key.user_name,
        password,
      })
      setRowTests((prev) => ({
        ...prev,
        [key.user_id]: { ok: result.ok, message: result.message },
      }))
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        handleError(err)
        return
      }
      setRowTests((prev) => ({
        ...prev,
        [key.user_id]: {
          ok: false,
          message: err instanceof Error ? err.message : String(err),
        },
      }))
    } finally {
      setBusy(false)
    }
  }

  const saveCredential = async (key: KeyInfo) => {
    const password = rowPasswords[key.user_id] ?? ''
    if (!password) return
    if (!regPassphrase) {
      setError('Enter the master passphrase used to encrypt the credentials.')
      return
    }
    // A single master passphrase must encrypt every credential: reject a
    // passphrase that differs from the one already used in this reset.
    if (savedPassphrase !== null && regPassphrase !== savedPassphrase) {
      setPassMismatch(true)
      return
    }
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      const { argon2_salt } = await api.argon2Salt(token)
      const k_user = await deriveKUser(regPassphrase, argon2_salt)
      const { ok } = await api.verifyPassphrase(token, k_user)
      if (!ok) {
        setPassMismatch(true)
        return
      }
      setPassMismatch(false)
      await api.updateUser(token, key.user_id, { password, k_user })
      if (savedPassphrase === null) setSavedPassphrase(regPassphrase)
      setRowPasswords((prev) => {
        const next = { ...prev }
        delete next[key.user_id]
        return next
      })
      setRowTests((prev) => {
        const next = { ...prev }
        delete next[key.user_id]
        return next
      })
      setNotice({ ok: true, text: `Re-encrypted credential #${key.user_id}` })
      await load()
    } catch (err) {
      handleError(err)
    } finally {
      setBusy(false)
    }
  }

  const changeReady =
    !busy &&
    !!change.current &&
    !!change.next &&
    change.next === change.confirm

  return (
    <div className="card unlock-panel">
      <div className="card-head">
        <div className="meta">
          <Key width={17} height={17} style={{ color: 'var(--accent)' }} />
          <h3>Master passphrase</h3>
          {pending.length > 0 && (
            <span className="badge count">{pending.length} pending</span>
          )}
        </div>
        <div className="actions">
          {mfaVerified ? (
            <span className="pill ok">
              <ShieldCheck width={14} height={14} /> MFA verified
            </span>
          ) : (
            <span className="pill">MFA not detected</span>
          )}
          <button onClick={() => void load()} disabled={loading || busy}>
            <Refresh width={14} height={14} /> Refresh
          </button>
        </div>
      </div>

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

      <div className="section-label">Change passphrase</div>
      <p className="muted small">
        Know your current passphrase? Enter it with a new one and every stored
        credential is re-encrypted in place — the credential values themselves
        are never changed.
      </p>
      <div className="form-grid">
        <label className="field">
          <span>Current passphrase</span>
          <div className="password-wrap">
            <SecretInput
              type={showChange ? 'text' : 'password'}
              value={change.current}
              placeholder="Current master passphrase"
              onChange={(e) => setChange({ ...change, current: e.target.value })}
            />
          </div>
        </label>
        <label className="field">
          <span>New passphrase</span>
          <div className="password-wrap">
            <SecretInput
              type={showChange ? 'text' : 'password'}
              value={change.next}
              placeholder="New master passphrase"
              onChange={(e) => setChange({ ...change, next: e.target.value })}
            />
          </div>
        </label>
        <label className="field">
          <span>Confirm new passphrase</span>
          <div className="password-wrap">
            <SecretInput
              type={showChange ? 'text' : 'password'}
              value={change.confirm}
              placeholder="Repeat new passphrase"
              onChange={(e) => setChange({ ...change, confirm: e.target.value })}
            />
            <button
              type="button"
              className="toggle-visibility"
              onClick={() => setShowChange((s) => !s)}
              tabIndex={-1}
              aria-label={showChange ? 'Hide passphrases' : 'Show passphrases'}
            >
              {showChange ? (
                <EyeOff width={15} height={15} />
              ) : (
                <Eye width={15} height={15} />
              )}
            </button>
          </div>
        </label>
      </div>
      {change.confirm && change.next !== change.confirm && (
        <p className="error">The new passphrases do not match.</p>
      )}
      <div className="form-actions">
        <button
          className="primary"
          onClick={() => void runChange()}
          disabled={!changeReady}
        >
          <Key width={14} height={14} />{' '}
          {busy ? 'Working…' : 'Re-encrypt all credentials'}
        </button>
      </div>

      <div className="section-label">Forgot your passphrase?</div>
      <div className="warning">
        <AlertTriangle width={16} height={16} className="warn-icon" />
        <span>
          Without the passphrase the stored credentials cannot be recovered.
          Reset to clear every credential you own, then re-register each one
          below with its value and a new passphrase.
        </span>
      </div>
      <div className="form-actions">
        <button className="danger" onClick={() => void runReset()} disabled={busy}>
          {busy ? 'Working…' : 'Reset all credentials'}
        </button>
      </div>

      {pending.length > 0 && (
        <>
          <div className="section-label">
            Re-register credentials ({pending.length})
          </div>
          <p className="muted small">
            Set the master passphrase to use from now on, then re-enter each
            credential. You can leave any of them unset to update later.
          </p>
          <label className="field grow">
            <span>Master passphrase</span>
            <div className="input-with-icon password-wrap">
              <span className="left-icon">
                <Key width={14} height={14} />
              </span>
              <SecretInput
                type={showRegPass ? 'text' : 'password'}
                value={regPassphrase}
                placeholder="Client-side encryption passphrase"
                onChange={(e) => {
                  const value = e.target.value
                  setRegPassphrase(value)
                  // Immediate feedback when the passphrase is known in memory;
                  // otherwise re-validate on blur (against the stored blob).
                  setPassMismatch(
                    savedPassphrase !== null && value !== savedPassphrase,
                  )
                }}
                onBlur={() => void validateRegPassphrase()}
              />
              <button
                type="button"
                className="toggle-visibility"
                onClick={() => setShowRegPass((s) => !s)}
                tabIndex={-1}
                aria-label={showRegPass ? 'Hide passphrase' : 'Show passphrase'}
              >
                {showRegPass ? (
                  <EyeOff width={15} height={15} />
                ) : (
                  <Eye width={15} height={15} />
                )}
              </button>
            </div>
          </label>
          {passMismatch && <p className="error small">{PASSPHRASE_MISMATCH}</p>}
          {loading ? (
            <p className="muted">Loading…</p>
          ) : (
            <table className="table">
              <thead>
                <tr>
                  <th>Credential</th>
                  <th>Cluster</th>
                  <th>Credential value</th>
                  <th className="right">Action</th>
                </tr>
              </thead>
              <tbody>
                {pending.map((key) => (
                  <tr key={key.user_id}>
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
                      <div className="password-wrap">
                        <SecretInput
                          type={showRowPass[key.user_id] ? 'text' : 'password'}
                          value={rowPasswords[key.user_id] ?? ''}
                          placeholder="Re-enter credential value"
                          onChange={(e) => {
                            const value = e.target.value
                            setRowPasswords((prev) => ({
                              ...prev,
                              [key.user_id]: value,
                            }))
                            // Any edit invalidates a previous test result.
                            setRowTests((prev) => {
                              const next = { ...prev }
                              delete next[key.user_id]
                              return next
                            })
                          }}
                        />
                        <button
                          type="button"
                          className="toggle-visibility"
                          onClick={() =>
                            setShowRowPass((prev) => ({
                              ...prev,
                              [key.user_id]: !prev[key.user_id],
                            }))
                          }
                          tabIndex={-1}
                          aria-label="Toggle password visibility"
                        >
                          {showRowPass[key.user_id] ? (
                            <EyeOff width={15} height={15} />
                          ) : (
                            <Eye width={15} height={15} />
                          )}
                        </button>
                      </div>
                      {rowTests[key.user_id] && (
                        <div className="row-test">
                          {rowTests[key.user_id].ok ? (
                            <span className="pill ok">
                              <ShieldCheck width={13} height={13} /> Connection
                              test passed
                            </span>
                          ) : (
                            <span className="pill error">
                              <AlertTriangle width={13} height={13} /> Connection
                              test failed: {rowTests[key.user_id].message}
                            </span>
                          )}
                        </div>
                      )}
                    </td>
                    <td className="right nowrap">
                      <button
                        onClick={() => void testCredential(key)}
                        disabled={busy || !(rowPasswords[key.user_id] ?? '')}
                      >
                        <Zap width={13} height={13} /> Test
                      </button>{' '}
                      <button
                        className="primary"
                        onClick={() => void saveCredential(key)}
                        disabled={
                          busy ||
                          !regPassphrase ||
                          passMismatch ||
                          !(rowPasswords[key.user_id] ?? '') ||
                          !rowTests[key.user_id]?.ok
                        }
                      >
                        <Save width={13} height={13} /> Save
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </>
      )}
    </div>
  )
}
