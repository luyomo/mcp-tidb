import { useCallback, useEffect, useState } from 'react'
import { useAuth } from 'react-oidc-context'
import { api, ApiError } from '../api/client'
import { useMfaVerified } from '../auth/mfa'
import {
  ConnectionForm,
  connectionToForm,
  emptyForm,
  type ConnectionFormState,
} from '../components/ConnectionForm'
import { UserPanel } from '../components/UserPanel'
import { deriveKUser } from '../crypto/kdf'
import type { Connection, ConnectionTestResult } from '../types'

type Mode = 'idle' | 'create' | 'edit'

export function ConnectionsPage() {
  const { user, signinRedirect, signoutRedirect } = useAuth()
  const token = user?.access_token ?? ''
  const mfaVerified = useMfaVerified()

  const [connections, setConnections] = useState<Connection[]>([])
  const [mode, setMode] = useState<Mode>('idle')
  const [selected, setSelected] = useState<Connection | null>(null)
  const [form, setForm] = useState<ConnectionFormState>(emptyForm)
  const [testResult, setTestResult] = useState<ConnectionTestResult | null>(null)
  const [loading, setLoading] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const onUnauthorized = useCallback(() => {
    void signinRedirect()
  }, [signinRedirect])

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
    if (!token) return
    setLoading(true)
    setError(null)
    try {
      setConnections(await api.listConnections(token))
    } catch (err) {
      handleError(err)
    } finally {
      setLoading(false)
    }
  }, [token, handleError])

  useEffect(() => {
    void load()
  }, [load])

  const startCreate = () => {
    setMode('create')
    setSelected(null)
    setForm(emptyForm)
    setTestResult(null)
    setError(null)
  }

  const startEdit = (connection: Connection) => {
    setMode('edit')
    setSelected(connection)
    setForm(connectionToForm(connection))
    setTestResult(null)
    setError(null)
  }

  const cancel = () => {
    setMode('idle')
    setSelected(null)
    setTestResult(null)
    setError(null)
  }

  const port = Number(form.port)

  const runTest = async () => {
    setBusy(true)
    setError(null)
    setTestResult(null)
    try {
      setTestResult(
        await api.testConnection(token, {
          db_name: form.db_name,
          db_type: form.db_type,
          endpoint: form.endpoint,
          port,
          user_name: form.user_name,
          password: form.password,
        }),
      )
    } catch (err) {
      handleError(err)
    } finally {
      setBusy(false)
    }
  }

  const submit = async () => {
    setBusy(true)
    setError(null)
    try {
      if (mode === 'create') {
        if (form.passphrase !== form.passphraseConfirm) {
          setError('Passphrases do not match.')
          return
        }
        const { argon2_salt } = await api.argon2Salt(token)
        const k_user = await deriveKUser(form.passphrase, argon2_salt)
        const { ok } = await api.verifyPassphrase(token, k_user)
        if (!ok) {
          setError(
            'Incorrect master passphrase. Verify it against your previously saved passphrase.',
          )
          return
        }
        const created = await api.createConnection(token, {
          db_name: form.db_name,
          db_type: form.db_type,
          endpoint: form.endpoint,
          port,
          description: form.description,
          user_name: form.user_name,
          password: form.password,
          user_description: form.user_description,
          k_user,
        })
        await load()
        setMode('edit')
        setSelected(created)
        setForm(connectionToForm(created))
      } else if (mode === 'edit' && selected) {
        const updated = await api.updateConnection(token, selected.id, {
          db_name: form.db_name,
          db_type: form.db_type,
          endpoint: form.endpoint,
          port,
          description: form.description,
        })
        await load()
        setSelected(updated)
        setForm(connectionToForm(updated))
      }
    } catch (err) {
      handleError(err)
    } finally {
      setBusy(false)
    }
  }

  const remove = async (connection: Connection) => {
    if (
      !window.confirm(
        `Delete connection "${connection.db_name}" and its credentials?`,
      )
    ) {
      return
    }
    setBusy(true)
    setError(null)
    try {
      await api.deleteConnection(token, connection.id)
      if (selected?.id === connection.id) {
        setMode('idle')
        setSelected(null)
      }
      await load()
    } catch (err) {
      handleError(err)
    } finally {
      setBusy(false)
    }
  }

  const editingId = mode === 'edit' ? selected?.id : undefined

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">MCP Admin</div>
        <div className="spacer" />
        {mfaVerified ? (
          <span className="muted small">MFA verified</span>
        ) : (
          <span className="muted small">MFA not detected</span>
        )}
        <span className="muted">{user?.profile.sub}</span>
        <button onClick={() => void signoutRedirect()}>Sign out</button>
      </header>

      {error && <div className="banner error">{error}</div>}

      <div className="layout">
        <section className="col">
          <div className="card">
            <div className="card-head">
              <h3>Connections</h3>
              <div className="actions">
                <button onClick={() => void load()} disabled={loading}>
                  Refresh
                </button>
                <button className="primary" onClick={startCreate}>
                  New connection
                </button>
              </div>
            </div>

            {loading ? (
              <p className="muted">Loading…</p>
            ) : (
              <table className="table">
                <thead>
                  <tr>
                    <th>ID</th>
                    <th>Database</th>
                    <th>Endpoint</th>
                    <th>Description</th>
                    <th />
                  </tr>
                </thead>
                <tbody>
                  {connections.map((connection) => (
                    <tr
                      key={connection.id}
                      className={editingId === connection.id ? 'selected' : ''}
                    >
                      <td>{connection.id}</td>
                      <td>
                        {connection.db_name}
                        <div className="muted small">{connection.db_type}</div>
                      </td>
                      <td>
                        {connection.endpoint}:{connection.port}
                      </td>
                      <td>{connection.description}</td>
                      <td className="right nowrap">
                        <button onClick={() => startEdit(connection)}>
                          Edit
                        </button>
                        <button
                          className="danger"
                          onClick={() => void remove(connection)}
                          disabled={busy}
                        >
                          Delete
                        </button>
                      </td>
                    </tr>
                  ))}
                  {connections.length === 0 && (
                    <tr>
                      <td colSpan={5} className="muted">
                        No connections yet.
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            )}
          </div>
        </section>

        <section className="col">
          {mode !== 'idle' ? (
            <>
              <ConnectionForm
                mode={mode}
                value={form}
                onChange={setForm}
                onSubmit={() => void submit()}
                onCancel={cancel}
                onTest={() => void runTest()}
                busy={busy}
                testResult={testResult}
              />
              {mode === 'edit' && selected && (
                <UserPanel
                  token={token}
                  connectionId={selected.id}
                  onUnauthorized={onUnauthorized}
                />
              )}
            </>
          ) : (
            <div className="card muted">
              Select a connection, or create a new one.
            </div>
          )}
        </section>
      </div>
    </div>
  )
}
