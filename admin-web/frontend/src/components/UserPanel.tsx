import { useCallback, useEffect, useState } from 'react'
import { api, ApiError } from '../api/client'
import { useMfaVerified } from '../auth/mfa'
import { deriveKUser } from '../crypto/kdf'
import type { ConnectionUser } from '../types'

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
        <h3>Database users</h3>
        <span className="muted small">
          {mfaVerified ? 'MFA verified' : 'MFA not detected'}
        </span>
      </div>
      {error && <p className="error">{error}</p>}
      {loading ? (
        <p className="muted">Loading…</p>
      ) : (
        <table className="table">
          <thead>
            <tr>
              <th>ID</th>
              <th>User</th>
              <th>Description</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {users.map((user) => (
              <tr key={user.id}>
                <td>{user.id}</td>
                <td>{user.user_name}</td>
                <td>{user.description}</td>
                <td className="right">
                  <button
                    onClick={() =>
                      editingUserId === user.id
                        ? cancelEdit()
                        : startEdit(user)
                    }
                    disabled={busy}
                  >
                    {editingUserId === user.id ? 'Cancel edit' : 'Edit'}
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
                      <form
                        className="credential-edit"
                        onSubmit={(event) => {
                          event.preventDefault()
                          void saveUser(user.id)
                        }}
                      >
                        <strong>
                          Update and re-encrypt {user.user_name}
                        </strong>
                        <p className="muted small">
                          Re-enter the database password to verify it and
                          migrate this row to split-key encryption.
                        </p>
                        <div className="row">
                          <label>
                            Database user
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
                          <label>
                            Database password
                            <input
                              type="password"
                              value={editForm.password}
                              onChange={(event) =>
                                setEditForm({
                                  ...editForm,
                                  password: event.target.value,
                                })
                              }
                              required
                              autoComplete="new-password"
                            />
                          </label>
                          <label>
                            Master passphrase
                            <input
                              type="password"
                              value={editForm.passphrase}
                              onChange={(event) =>
                                setEditForm({
                                  ...editForm,
                                  passphrase: event.target.value,
                                })
                              }
                              required
                              autoComplete="new-password"
                            />
                          </label>
                          <label>
                            Confirm passphrase
                            <input
                              type="password"
                              value={editForm.passphraseConfirm}
                              onChange={(event) =>
                                setEditForm({
                                  ...editForm,
                                  passphraseConfirm: event.target.value,
                                })
                              }
                              required
                              autoComplete="new-password"
                            />
                          </label>
                        </div>
                        <label>
                          Description
                          <input
                            value={editForm.description}
                            onChange={(event) =>
                              setEditForm({
                                ...editForm,
                                description: event.target.value,
                              })
                            }
                          />
                        </label>
                        {editForm.passphraseConfirm &&
                          editForm.passphrase !==
                            editForm.passphraseConfirm && (
                            <p className="error">Passphrases do not match.</p>
                          )}
                        <div className="actions">
                          <button
                            type="button"
                            onClick={cancelEdit}
                            disabled={busy}
                          >
                            Cancel
                          </button>
                          <button
                            className="primary"
                            type="submit"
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
                      </form>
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

      <div className="row add-user">
        <input
          placeholder="user name"
          value={form.user_name}
          onChange={(e) => setForm({ ...form, user_name: e.target.value })}
        />
        <input
          placeholder="password"
          type="password"
          value={form.password}
          onChange={(e) => setForm({ ...form, password: e.target.value })}
        />
        <input
          placeholder="master passphrase"
          type="password"
          title="One passphrase protects all your DB credentials. Remember it — it cannot be recovered."
          value={form.passphrase}
          onChange={(e) => setForm({ ...form, passphrase: e.target.value })}
        />
        <input
          placeholder="description"
          value={form.description}
          onChange={(e) => setForm({ ...form, description: e.target.value })}
        />
        <button
          className="primary"
          onClick={() => void addUser()}
          disabled={
            busy || !form.user_name || !form.password || !form.passphrase
          }
        >
          Add user
        </button>
      </div>
      <p className="muted small">
        Your master passphrase is never sent to the server — only a derived key
        is. If you forget it, stored credentials cannot be recovered.
      </p>
    </div>
  )
}
