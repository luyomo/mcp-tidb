import { useCallback, useEffect, useState } from 'react'
import { api } from '../api/client'
import { useApiErrorHandler, useMfaVerified } from '../auth/mfa'
import { deriveKUser } from '../crypto/kdf'
import type { ApiKey } from '../types'
import { SecretInput } from './SecretInput'
import {
  AlertTriangle,
  Copy,
  Eye,
  EyeOff,
  Key,
  Plus,
  Refresh,
  ShieldCheck,
} from './icons'

interface Props {
  token: string
  onUnauthorized: () => void
}

const emptyForm = {
  name: '',
  kind: 'generic',
  key_id: '',
  description: '',
  secret: '',
  passphrase: '',
}

/**
 * Manage the caller's generic typed API keys — a second credential type sealed
 * with the same master passphrase as a database credential. Unlike a DB user
 * there is nothing to connect to, so a key is sealed and stored as-is.
 */
export function ApiKeyPanel({ token, onUnauthorized }: Props) {
  const mfaVerified = useMfaVerified()
  const [keys, setKeys] = useState<ApiKey[]>([])
  const [loading, setLoading] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const [form, setForm] = useState(emptyForm)
  const [showAddSecret, setShowAddSecret] = useState(false)
  const [showAddPass, setShowAddPass] = useState(false)

  const [editingId, setEditingId] = useState<number | null>(null)
  const [editForm, setEditForm] = useState({
    name: '',
    kind: '',
    key_id: '',
    description: '',
    secret: '',
    passphrase: '',
  })
  const [editOriginalKind, setEditOriginalKind] = useState('')
  const [showEditSecret, setShowEditSecret] = useState(false)
  const [showEditPass, setShowEditPass] = useState(false)

  const { handleError, needsSignIn, signInAgain } = useApiErrorHandler(
    onUnauthorized,
    setError,
  )

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      setKeys(await api.listApiKeys(token, true))
    } catch (err) {
      handleError(err)
    } finally {
      setLoading(false)
    }
  }, [token, handleError])

  useEffect(() => {
    void load()
  }, [load])

  /** Derive `K_user` from the passphrase and confirm it opens existing data. */
  const deriveAndVerify = async (passphrase: string): Promise<string | null> => {
    const { argon2_salt } = await api.argon2Salt(token)
    const k_user = await deriveKUser(passphrase, argon2_salt)
    const { ok } = await api.verifyPassphrase(token, k_user)
    if (!ok) {
      setError(
        'Incorrect master passphrase. Verify it against your previously saved passphrase.',
      )
      return null
    }
    return k_user
  }

  const addKey = async () => {
    setBusy(true)
    setError(null)
    try {
      const k_user = await deriveAndVerify(form.passphrase)
      if (!k_user) return
      await api.createApiKey(token, {
        name: form.name,
        kind: form.kind,
        key_id: form.key_id,
        description: form.description,
        secret: form.secret,
        k_user,
      })
      setForm(emptyForm)
      setShowAddSecret(false)
      setShowAddPass(false)
      await load()
    } catch (err) {
      handleError(err)
    } finally {
      setBusy(false)
    }
  }

  const startEdit = (key: ApiKey) => {
    setEditingId(key.id)
    setEditForm({
      name: key.name,
      kind: key.kind,
      key_id: key.key_id,
      description: key.description,
      secret: '',
      passphrase: '',
    })
    setEditOriginalKind(key.kind)
    setShowEditSecret(false)
    setShowEditPass(false)
    setError(null)
  }

  const cancelEdit = () => {
    setEditingId(null)
    setEditForm({
      name: '',
      kind: '',
      key_id: '',
      description: '',
      secret: '',
      passphrase: '',
    })
    setEditOriginalKind('')
  }

  const saveKey = async (id: number) => {
    setBusy(true)
    setError(null)
    try {
      if (editForm.secret) {
        // Rotating (or first sealing) the secret re-encrypts the row.
        const k_user = await deriveAndVerify(editForm.passphrase)
        if (!k_user) return
        await api.updateApiKey(token, id, {
          name: editForm.name,
          kind: editForm.kind,
          key_id: editForm.key_id,
          description: editForm.description,
          secret: editForm.secret,
          k_user,
        })
      } else {
        // Metadata-only update: `kind` is AAD-bound, so it can't change
        // without re-entering the secret.
        if (editForm.kind !== editOriginalKind) {
          setError('Changing the key kind requires re-entering the secret.')
          return
        }
        await api.updateApiKey(token, id, {
          name: editForm.name,
          kind: editForm.kind,
          key_id: editForm.key_id,
          description: editForm.description,
        })
      }
      cancelEdit()
      await load()
    } catch (err) {
      handleError(err)
    } finally {
      setBusy(false)
    }
  }

  const removeKey = async (id: number) => {
    if (!window.confirm('Delete this API key?')) return
    setBusy(true)
    setError(null)
    try {
      await api.deleteApiKey(token, id)
      if (editingId === id) cancelEdit()
      await load()
    } catch (err) {
      handleError(err)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="card">
      <div className="card-head">
        <div className="meta">
          <Key width={17} height={17} style={{ color: 'var(--accent)' }} />
          <h3>API keys</h3>
          <span className="badge count">{keys.length}</span>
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

      {loading ? (
        <p className="muted">Loading…</p>
      ) : (
        <table className="table">
          <thead>
            <tr>
              <th>ID</th>
              <th>Name</th>
              <th>Kind</th>
              <th>Key&nbsp;ID</th>
              <th className="right">Actions</th>
            </tr>
          </thead>
          <tbody>
            {keys.map((key) => (
              <tr key={key.id}>
                <td>{key.id}</td>
                <td>
                  <span className="mono">{key.name}</span>
                  <button
                    className="icon-btn"
                    onClick={() => void navigator.clipboard.writeText(key.name)}
                    title="Copy name"
                  >
                    <Copy width={12} height={12} />
                  </button>
                  {!key.has_secret && (
                    <span
                      className="pill"
                      title="Cleared by a passphrase reset — re-enter the secret to re-seal it"
                    >
                      pending
                    </span>
                  )}
                </td>
                <td>
                  <span className="badge type">{key.kind}</span>
                </td>
                <td>
                  <span className="mono muted">{key.key_id || '—'}</span>
                </td>
                <td className="right nowrap">
                  <button
                    onClick={() =>
                      editingId === key.id ? cancelEdit() : startEdit(key)
                    }
                    disabled={busy}
                  >
                    {editingId === key.id ? 'Cancel' : 'Edit'}
                  </button>
                  <button
                    className="danger"
                    onClick={() => void removeKey(key.id)}
                    disabled={busy}
                  >
                    Delete
                  </button>
                </td>
              </tr>
            ))}
            {keys.map(
              (key) =>
                editingId === key.id && (
                  <tr key={`edit-${key.id}`}>
                    <td colSpan={5}>
                      <div className="credential-edit">
                        <strong>Update {key.name}</strong>
                        <p className="muted small">
                          Edit the metadata, or enter the secret to (re-)seal it
                          with your master passphrase. Changing the kind
                          requires re-entering the secret.
                        </p>
                        <div className="form-grid">
                          <label className="field">
                            <span>Name</span>
                            <input
                              value={editForm.name}
                              onChange={(e) =>
                                setEditForm({
                                  ...editForm,
                                  name: e.target.value,
                                })
                              }
                              required
                            />
                          </label>
                          <label className="field">
                            <span>Kind / provider</span>
                            <input
                              placeholder="e.g. tidbcloud / openai / generic"
                              value={editForm.kind}
                              onChange={(e) =>
                                setEditForm({
                                  ...editForm,
                                  kind: e.target.value,
                                })
                              }
                            />
                          </label>
                          <label className="field">
                            <span>Public key id (optional)</span>
                            <input
                              placeholder="e.g. access key id / public key"
                              value={editForm.key_id}
                              onChange={(e) =>
                                setEditForm({
                                  ...editForm,
                                  key_id: e.target.value,
                                })
                              }
                            />
                          </label>
                          <label className="field">
                            <span>Description</span>
                            <input
                              value={editForm.description}
                              onChange={(e) =>
                                setEditForm({
                                  ...editForm,
                                  description: e.target.value,
                                })
                              }
                            />
                          </label>
                          <label className="field">
                            <span>Secret (leave blank to keep)</span>
                            <div className="password-wrap">
                              <SecretInput
                                type={showEditSecret ? 'text' : 'password'}
                                placeholder="API key / secret"
                                value={editForm.secret}
                                onChange={(e) =>
                                  setEditForm({
                                    ...editForm,
                                    secret: e.target.value,
                                  })
                                }
                              />
                              <button
                                type="button"
                                className="toggle-visibility"
                                onClick={() => setShowEditSecret((s) => !s)}
                                tabIndex={-1}
                                aria-label="Toggle secret visibility"
                              >
                                {showEditSecret ? (
                                  <EyeOff width={15} height={15} />
                                ) : (
                                  <Eye width={15} height={15} />
                                )}
                              </button>
                            </div>
                          </label>
                          <label className="field">
                            <span>Master passphrase (for the secret)</span>
                            <div className="password-wrap">
                              <SecretInput
                                type={showEditPass ? 'text' : 'password'}
                                placeholder="Client-side encryption passphrase"
                                value={editForm.passphrase}
                                onChange={(e) =>
                                  setEditForm({
                                    ...editForm,
                                    passphrase: e.target.value,
                                  })
                                }
                                disabled={!editForm.secret}
                              />
                              <button
                                type="button"
                                className="toggle-visibility"
                                onClick={() => setShowEditPass((s) => !s)}
                                tabIndex={-1}
                                aria-label="Toggle passphrase visibility"
                              >
                                {showEditPass ? (
                                  <EyeOff width={15} height={15} />
                                ) : (
                                  <Eye width={15} height={15} />
                                )}
                              </button>
                            </div>
                          </label>
                        </div>
                        <div className="form-actions">
                          <button
                            type="button"
                            onClick={cancelEdit}
                            disabled={busy}
                          >
                            Cancel
                          </button>
                          <button
                            className="primary"
                            onClick={() => void saveKey(key.id)}
                            disabled={
                              busy ||
                              !editForm.name ||
                              (!!editForm.secret && !editForm.passphrase)
                            }
                          >
                            {busy ? 'Saving…' : 'Save'}
                          </button>
                        </div>
                      </div>
                    </td>
                  </tr>
                ),
            )}
            {keys.length === 0 && (
              <tr>
                <td colSpan={5} className="muted">
                  No API keys yet.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      )}

      <div className="section-label">Add API key</div>

      <div className="form-grid">
        <label className="field">
          <span>Name</span>
          <input
            placeholder="e.g. tidbcloud-prod"
            value={form.name}
            onChange={(e) => setForm({ ...form, name: e.target.value })}
          />
        </label>
        <label className="field">
          <span>Kind / provider</span>
          <input
            placeholder="e.g. tidbcloud / openai / generic"
            value={form.kind}
            onChange={(e) => setForm({ ...form, kind: e.target.value })}
          />
        </label>
        <label className="field">
          <span>Public key id (optional)</span>
          <input
            placeholder="e.g. access key id / public key"
            value={form.key_id}
            onChange={(e) => setForm({ ...form, key_id: e.target.value })}
          />
        </label>
        <label className="field">
          <span>Description</span>
          <input
            placeholder="e.g. TiDB Cloud API key for the MCP server"
            value={form.description}
            onChange={(e) => setForm({ ...form, description: e.target.value })}
          />
        </label>
        <label className="field">
          <span>Secret</span>
          <div className="password-wrap">
            <SecretInput
              type={showAddSecret ? 'text' : 'password'}
              placeholder="API key / secret"
              value={form.secret}
              onChange={(e) => setForm({ ...form, secret: e.target.value })}
            />
            <button
              type="button"
              className="toggle-visibility"
              onClick={() => setShowAddSecret((s) => !s)}
              tabIndex={-1}
              aria-label="Toggle secret visibility"
            >
              {showAddSecret ? (
                <EyeOff width={15} height={15} />
              ) : (
                <Eye width={15} height={15} />
              )}
            </button>
          </div>
        </label>
        <label className="field">
          <span>Master passphrase</span>
          <div className="input-with-icon password-wrap">
            <span className="left-icon">
              <Key width={14} height={14} />
            </span>
            <SecretInput
              type={showAddPass ? 'text' : 'password'}
              placeholder="Client-side encryption passphrase"
              value={form.passphrase}
              onChange={(e) => setForm({ ...form, passphrase: e.target.value })}
            />
            <button
              type="button"
              className="toggle-visibility"
              onClick={() => setShowAddPass((s) => !s)}
              tabIndex={-1}
              aria-label="Toggle passphrase visibility"
            >
              {showAddPass ? (
                <EyeOff width={15} height={15} />
              ) : (
                <Eye width={15} height={15} />
              )}
            </button>
          </div>
        </label>
      </div>

      <div className="form-actions">
        <button
          className="primary"
          onClick={() => void addKey()}
          disabled={
            busy ||
            !form.name ||
            !form.kind ||
            !form.secret ||
            !form.passphrase
          }
        >
          <Plus width={14} height={14} /> Add API key
        </button>
      </div>

      <div className="warning">
        <AlertTriangle width={16} height={16} className="warn-icon" />
        <span>
          The key is sealed client-side with your master passphrase, which is
          never sent to the server — only a derived key is. The kind is bound to
          the sealed secret, so changing it requires re-entering the secret.
        </span>
      </div>
    </div>
  )
}
