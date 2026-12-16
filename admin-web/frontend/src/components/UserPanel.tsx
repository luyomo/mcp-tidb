import { useCallback, useEffect, useState } from 'react'
import { api } from '../api/client'
import { useApiErrorHandler, useMfaVerified } from '../auth/mfa'
import { deriveKUser } from '../crypto/kdf'
import type { ConnectionUser } from '../types'
import { SecretInput } from './SecretInput'
import {
  AlertTriangle,
  Copy,
  Eye,
  EyeOff,
  Key,
  Plus,
  ShieldCheck,
  Users,
} from './icons'

interface Props {
  token: string
  connectionId: number
  onUnauthorized: () => void
}

export function UserPanel({ token, connectionId, onUnauthorized }: Props) {
  const mfaVerified = useMfaVerified()
  const [users, setUsers] = useState<ConnectionUser[]>([])
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [editingUserId, setEditingUserId] = useState<number | null>(null)
  const [editForm, setEditForm] = useState({
    user_name: '',
    password: '',
    description: '',
    passphrase: '',
    passphraseConfirm: '',
  })
  const [form, setForm] = useState({
    user_name: '',
    password: '',
    description: '',
    passphrase: '',
  })
  const [showAddPw, setShowAddPw] = useState(false)
  const [showAddPass, setShowAddPass] = useState(false)

  const { handleError, needsSignIn, signInAgain } = useApiErrorHandler(
    onUnauthorized,
    setError,
  )

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      setUsers(await api.listUsers(token, connectionId))
    } catch (err) {
      handleError(err)
    } finally {
      setLoading(false)
    }
  }, [token, connectionId, handleError])

  useEffect(() => {
    void load()
  }, [load])

  const addUser = async () => {
    setBusy(true)
    setError(null)
    try {
      const { argon2_salt } = await api.argon2Salt(token)
      const k_user = await deriveKUser(form.passphrase, argon2_salt)
      const { ok } = await api.verifyPassphrase(token, k_user)
      if (!ok) {
        setError(
          'Incorrect master passphrase. Verify it against your previously saved passphrase.',
        )
        return
      }
      await api.addUser(token, connectionId, {
        user_name: form.user_name,
        password: form.password,
        description: form.description,
        k_user,
      })
      setForm({ user_name: '', password: '', description: '', passphrase: '' })
      setShowAddPw(false)
      setShowAddPass(false)
      await load()
    } catch (err) {
      handleError(err)
    } finally {
      setBusy(false)
    }
  }

  const startEdit = (user: ConnectionUser) => {
    setEditingUserId(user.id)
    setEditForm({
      user_name: user.user_name,
      password: '',
      description: user.description ?? '',
      passphrase: '',
      passphraseConfirm: '',
    })
    setError(null)
  }

  const cancelEdit = () => {
    setEditingUserId(null)
    setEditForm({
      user_name: '',
      password: '',
      description: '',
      passphrase: '',
      passphraseConfirm: '',
    })
  }

  const saveUser = async (userId: number) => {
    if (editForm.passphrase !== editForm.passphraseConfirm) {
      setError('Passphrases do not match.')
      return
    }
    setBusy(true)
    setError(null)
    try {
      const { argon2_salt } = await api.argon2Salt(token)
      const k_user = await deriveKUser(editForm.passphrase, argon2_salt)
      const { ok } = await api.verifyPassphrase(token, k_user)
      if (!ok) {
        setError('Incorrect master passphrase.')
        return
      }
      await api.updateUser(token, userId, {
        user_name: editForm.user_name,
        password: editForm.password,
        description: editForm.description,
        k_user,
      })
      cancelEdit()
      await load()
    } catch (err) {
      handleError(err)
    } finally {
      setBusy(false)
    }
  }

  const removeUser = async (id: number) => {
    if (!window.confirm('Delete this credential?')) return
    setBusy(true)
    setError(null)
    try {
      await api.deleteUser(token, id)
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
          <Users width={17} height={17} style={{ color: 'var(--accent)' }} />
          <h3>Database users</h3>
        </div>
        {mfaVerified ? (
          <span className="pill ok">
            <ShieldCheck width={14} height={14} /> MFA verified
          </span>
        ) : (
          <span className="pill">MFA not detected</span>
        )}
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
              <th>User</th>
              <th>Description</th>
              <th className="right">Actions</th>
            </tr>
          </thead>
          <tbody>
            {users.map((user) => (
              <tr key={user.id}>
                <td>{user.id}</td>
                <td>
                  <span className="mono">{user.user_name}</span>
                  <button
                    className="icon-btn"
                    onClick={() =>
                      void navigator.clipboard.writeText(user.user_name)
                    }
                    title="Copy username"
                  >
                    <Copy width={12} height={12} />
                  </button>
                </td>
                <td>
                  {user.description || (
                    <span className="pill warn">
                      <AlertTriangle width={12} height={12} /> No description
                    </span>
                  )}
                </td>
                <td className="right nowrap">
                  <button
                    onClick={() =>
                      editingUserId === user.id
                        ? cancelEdit()
                        : startEdit(user)
                    }
                    disabled={busy}
                  >
                    {editingUserId === user.id ? 'Cancel' : 'Edit'}
                  </button>
                  <button
                    className="danger"
                    onClick={() => void removeUser(user.id)}
                    disabled={busy}
                  >
                    Delete
                  </button>
                </td>
              </tr>
            ))}
            {users.map(
              (user) =>
                editingUserId === user.id && (
                  <tr key={`edit-${user.id}`}>
                    <td colSpan={4}>
                      <div className="credential-edit">
                        <strong>Update and re-encrypt {user.user_name}</strong>
                        <p className="muted small">
                          Re-enter the database password to verify it and
                          re-encrypt this row with your master passphrase.
                        </p>
                        <div className="form-grid">
                          <label className="field">
                            <span>Database user</span>
                            <input
                              value={editForm.user_name}
                              onChange={(event) =>
                                setEditForm({
                                  ...editForm,
                                  user_name: event.target.value,
                                })
                              }
                              required
                            />
                          </label>
                          <label className="field">
                            <span>Database password</span>
                            <div className="password-wrap">
                              <SecretInput
                                type="password"
                                value={editForm.password}
                                onChange={(event) =>
                                  setEditForm({
                                    ...editForm,
                                    password: event.target.value,
                                  })
                                }
                                required
                              />
                            </div>
                          </label>
                          <label className="field">
                            <span>Master passphrase</span>
                            <SecretInput
                              type="password"
                              value={editForm.passphrase}
                              onChange={(event) =>
                                setEditForm({
                                  ...editForm,
                                  passphrase: event.target.value,
                                })
                              }
                              required
                            />
                          </label>
                          <label className="field">
                            <span>Confirm passphrase</span>
                            <SecretInput
                              type="password"
                              value={editForm.passphraseConfirm}
                              onChange={(event) =>
                                setEditForm({
                                  ...editForm,
                                  passphraseConfirm: event.target.value,
                                })
                              }
                              required
                            />
                          </label>
                          <label className="field full">
                            <span>
                              Description
                              {!editForm.description && (
                                <span className="pill warn">
                                  <AlertTriangle width={12} height={12} /> No
                                  description
                                </span>
                              )}
                            </span>
                            <input
                              value={editForm.description}
                              onChange={(event) =>
                                setEditForm({
                                  ...editForm,
                                  description: event.target.value,
                                })
                              }
                              placeholder="e.g. read-only reporting for the yomo quiz dev cluster"
                            />
                          </label>
                          {editForm.passphraseConfirm &&
                            editForm.passphrase !==
                              editForm.passphraseConfirm && (
                              <p className="error full" style={{ margin: 0 }}>
                                Passphrases do not match.
                              </p>
                            )}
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
                            onClick={() => void saveUser(user.id)}
                            disabled={
                              busy ||
                              !editForm.user_name ||
                              !editForm.password ||
                              !editForm.passphrase ||
                              editForm.passphrase !==
                                editForm.passphraseConfirm
                            }
                          >
                            {busy ? 'Updating…' : 'Update & encrypt'}
                          </button>
                        </div>
                      </div>
                    </td>
                  </tr>
                ),
            )}
            {users.length === 0 && (
              <tr>
                <td colSpan={4} className="muted">
                  No users yet.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      )}

      <div className="section-label">Add database credential</div>

      <div className="form-grid">
        <label className="field">
          <span>Username</span>
          <input
            placeholder="e.g. 3zbmBbveDMxFE8A.mcp_rw"
            value={form.user_name}
            onChange={(e) => setForm({ ...form, user_name: e.target.value })}
          />
        </label>
        <label className="field">
          <span>Password</span>
          <div className="password-wrap">
            <SecretInput
              type={showAddPw ? 'text' : 'password'}
              placeholder="Database user password"
              value={form.password}
              onChange={(e) => setForm({ ...form, password: e.target.value })}
            />
            <button
              type="button"
              className="toggle-visibility"
              onClick={() => setShowAddPw((s) => !s)}
              tabIndex={-1}
              aria-label={showAddPw ? 'Hide password' : 'Show password'}
            >
              {showAddPw ? (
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
              aria-label={showAddPass ? 'Hide passphrase' : 'Show passphrase'}
            >
              {showAddPass ? (
                <EyeOff width={15} height={15} />
              ) : (
                <Eye width={15} height={15} />
              )}
            </button>
          </div>
        </label>
        <label className="field">
          <span>
            Description
            {!form.description && (
              <span className="pill warn">
                <AlertTriangle width={12} height={12} /> No description
              </span>
            )}
          </span>
          <input
            placeholder="e.g. read-only reporting for the yomo quiz dev cluster"
            value={form.description}
            onChange={(e) => setForm({ ...form, description: e.target.value })}
          />
          <span className="hint">
            Describe this database user and its cluster so the MCP server can pick
            the right one.
          </span>
        </label>
      </div>

      <div className="form-actions">
        <button
          className="primary"
          onClick={() => void addUser()}
          disabled={
            busy || !form.user_name || !form.password || !form.passphrase
          }
        >
          <Plus width={14} height={14} /> Add user
        </button>
      </div>

      <div className="warning">
        <AlertTriangle width={16} height={16} className="warn-icon" />
        <span>
          Your master passphrase is never sent to the server — only a derived
          key is. If you forget it, stored credentials cannot be recovered.
        </span>
      </div>
    </div>
  )
}
