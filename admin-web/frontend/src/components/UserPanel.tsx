import { useCallback, useEffect, useState } from 'react'
import { api, ApiError } from '../api/client'
import type { ConnectionUser } from '../types'

interface Props {
  token: string
  connectionId: number
  onUnauthorized: () => void
}

export function UserPanel({ token, connectionId, onUnauthorized }: Props) {
  const [users, setUsers] = useState<ConnectionUser[]>([])
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [form, setForm] = useState({
    user_name: '',
    password: '',
    description: '',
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
      await api.addUser(token, connectionId, form)
      setForm({ user_name: '', password: '', description: '' })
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
      <h3>Database users</h3>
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
                    className="danger"
                    onClick={() => void removeUser(user.id)}
                    disabled={busy}
                  >
                    Delete
                  </button>
                </td>
              </tr>
            ))}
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
          placeholder="description"
          value={form.description}
          onChange={(e) => setForm({ ...form, description: e.target.value })}
        />
        <button
          className="primary"
          onClick={() => void addUser()}
          disabled={busy || !form.user_name || !form.password}
        >
          Add user
        </button>
      </div>
    </div>
  )
}
