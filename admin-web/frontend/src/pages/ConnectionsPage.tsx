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
import type { Connection, ConnectionTestResult, UnlockResult } from '../types'
import {
  Copy,
  Database,
  Key,
  LogOut,
  Refresh,
  Plus,
  Search,
  ShieldCheck,
  X,
  Zap,
} from '../components/icons'

type Mode = 'idle' | 'create' | 'edit'

interface SavedTestState {
  name: string
  result: ConnectionTestResult
  latencyMs: number
  at: Date
}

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
  const [filter, setFilter] = useState('')
  const [savedTest, setSavedTest] = useState<SavedTestState | null>(null)
  const [testingId, setTestingId] = useState<number | null>(null)
  const [testFor, setTestFor] = useState<Connection | null>(null)
  const [testPassphrase, setTestPassphrase] = useState('')
  const [copied, setCopied] = useState(false)
  const [unlockOpen, setUnlockOpen] = useState(false)
  const [unlockPassphrase, setUnlockPassphrase] = useState('')
  const [unlocking, setUnlocking] = useState(false)
  const [unlockResult, setUnlockResult] = useState<UnlockResult | null>(null)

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

  const startTest = (connection: Connection) => {
    setTestFor(connection)
    setTestPassphrase('')
    setSavedTest(null)
    setError(null)
  }

  const runSavedTest = async () => {
    if (!testFor || !testPassphrase) return
    setTestingId(testFor.id)
    setSavedTest(null)
    setError(null)
    const start = performance.now()
    try {
      const { argon2_salt } = await api.argon2Salt(token)
      const k_user = await deriveKUser(testPassphrase, argon2_salt)
      const result = await api.testSavedConnection(token, testFor.id, k_user)
      setSavedTest({
        name: testFor.db_name,
        result,
        latencyMs: Math.round(performance.now() - start),
        at: new Date(),
      })
      setTestFor(null)
      setTestPassphrase('')
    } catch (err) {
      handleError(err)
    } finally {
      setTestingId(null)
    }
  }

  const closeUnlock = () => {
    setUnlockOpen(false)
    setUnlockPassphrase('')
  }

  const runUnlock = async () => {
    if (!unlockPassphrase) return
    setUnlocking(true)
    setError(null)
    setUnlockResult(null)
    try {
      const { argon2_salt } = await api.argon2Salt(token)
      const k_user = await deriveKUser(unlockPassphrase, argon2_salt)
      const result = await api.unlock(token, k_user)
      setUnlockResult(result)
      setUnlockPassphrase('')
      if (result.ok) setUnlockOpen(false)
    } catch (err) {
      handleError(err)
    } finally {
      setUnlocking(false)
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

  const copySub = async () => {
    const sub = user?.profile.sub
    if (!sub) return
    try {
      await navigator.clipboard.writeText(sub)
      setCopied(true)
      setTimeout(() => setCopied(false), 1200)
    } catch {
      /* ignore */
    }
  }

  const filtered = connections.filter((c) => {
    const q = filter.trim().toLowerCase()
    if (!q) return true
    return (
      c.db_name.toLowerCase().includes(q) ||
      c.endpoint.toLowerCase().includes(q) ||
      (c.description ?? '').toLowerCase().includes(q)
    )
  })

  const editingId = mode === 'edit' ? selected?.id : undefined

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          <span className="brand-logo">
            <Database width={18} height={18} />
          </span>
          MCP Admin
        </div>
        <span className="pill">Zero-Trust Control Plane</span>
        <div className="spacer" />
        <button
          onClick={() => {
            setUnlockOpen((v) => !v)
            setUnlockResult(null)
          }}
          title="Unlock your credentials on the MCP server"
        >
          <Key width={15} height={15} /> Unlock
        </button>
        {mfaVerified ? (
          <span className="pill ok">
            <ShieldCheck width={14} height={14} /> MFA verified
          </span>
        ) : (
          <span className="pill">MFA not detected</span>
        )}
        <span className="sub-chip" title={user?.profile.sub}>
          {user?.profile.sub}
          <button
            className="icon-btn"
            onClick={copySub}
            title={copied ? 'Copied' : 'Copy sub'}
            aria-label="Copy subject id"
          >
            <Copy width={13} height={13} />
          </button>
        </span>
        <button onClick={() => void signoutRedirect()}>
          <LogOut width={15} height={15} /> Sign out
        </button>
      </header>

      {unlockOpen && (
        <div className="banner unlock">
          <Key width={16} height={16} />
          <span className="text">Unlock your credentials on the MCP server</span>
          <div className="input-with-icon password-wrap unlock-input">
            <span className="left-icon">
              <Key width={14} height={14} />
            </span>
            <input
              type="password"
              value={unlockPassphrase}
              autoFocus
              autoComplete="off"
              placeholder="Master passphrase"
              onChange={(e) => setUnlockPassphrase(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') void runUnlock()
                if (e.key === 'Escape') closeUnlock()
              }}
            />
          </div>
          <button
            className="primary"
            onClick={() => void runUnlock()}
            disabled={!unlockPassphrase || unlocking}
          >
            {unlocking ? 'Unlocking…' : 'Unlock'}
          </button>
          <button onClick={closeUnlock} disabled={unlocking}>
            Cancel
          </button>
        </div>
      )}

      {unlockResult && (
        <div className={unlockResult.ok ? 'banner' : 'banner error'}>
          <span className="dot" />
          <span className="text">
            {unlockResult.ok
              ? `Unlocked ${unlockResult.credentials ?? 0} credential(s) — valid for ${unlockResult.expires_in ?? 0}s`
              : (unlockResult.message ?? 'Unlock failed')}
          </span>
          <span className="meta">
            <button
              className="icon-btn"
              onClick={() => setUnlockResult(null)}
              aria-label="Dismiss"
            >
              <X width={14} height={14} />
            </button>
          </span>
        </div>
      )}

      {error && <div className="banner error">{error}</div>}
      {savedTest && (
        <div className={savedTest.result.ok ? 'banner' : 'banner error'}>
          <span className="dot" />
          <span className="text">
            {savedTest.name}:{' '}
            {savedTest.result.ok
              ? `connection OK${savedTest.result.server_version ? ` — ${savedTest.result.server_version}` : ''}`
              : savedTest.result.message}
          </span>
          <span className="meta">
            <span className="latency">{savedTest.latencyMs}ms</span>
            <span>Just now</span>
            <button
              className="icon-btn"
              onClick={() => setSavedTest(null)}
              aria-label="Dismiss"
            >
              <X width={14} height={14} />
            </button>
          </span>
        </div>
      )}

      <div className="layout">
        <section className="col">
          <div className="card">
            <div className="card-head">
              <div className="meta">
                <h3>Connections</h3>
                <span className="badge count">{connections.length}</span>
              </div>
              <div className="actions">
                <button onClick={() => void load()} disabled={loading}>
                  <Refresh width={14} height={14} /> Refresh
                </button>
                <button className="primary" onClick={startCreate}>
                  <Plus width={14} height={14} /> New connection
                </button>
              </div>
            </div>

            <div className="search">
              <span className="search-icon">
                <Search width={15} height={15} />
              </span>
              <input
                placeholder="Filter by database, host, or description…"
                value={filter}
                onChange={(e) => setFilter(e.target.value)}
              />
            </div>

            {loading ? (
              <p className="muted">Loading…</p>
            ) : (
              <div className="conn-list">
                <div className="conn-head">
                  <span>ID · Target endpoint</span>
                  <span>Quick actions</span>
                </div>
                {filtered.map((connection) => (
                  <div
                    key={connection.id}
                    className={
                      'conn-card' +
                      (editingId === connection.id ? ' selected' : '')
                    }
                    onClick={() => startEdit(connection)}
                  >
                    <div className="conn-row">
                      <span className="badge">#{connection.id}</span>
                      <span className="conn-name grow">
                        {connection.db_name}
                      </span>
                      <span className="badge type">{connection.db_type}</span>
                      <div className="actions">
                        <button
                          onClick={(e) => {
                            e.stopPropagation()
                            startTest(connection)
                          }}
                          disabled={busy || testingId === connection.id}
                        >
                          <Zap width={13} height={13} />
                          {testingId === connection.id
                            ? 'Testing…'
                            : 'Test'}
                        </button>
                        <button
                          onClick={(e) => {
                            e.stopPropagation()
                            startEdit(connection)
                          }}
                        >
                          Edit
                        </button>
                      </div>
                    </div>
                    <div className="conn-endpoint">
                      <span className="endpoint-text">
                        {connection.endpoint}:{connection.port}
                      </span>
                      <button
                        className="icon-btn"
                        onClick={(e) => {
                          e.stopPropagation()
                          void navigator.clipboard.writeText(
                            `${connection.endpoint}:${connection.port}`,
                          )
                        }}
                        title="Copy endpoint"
                      >
                        <Copy width={12} height={12} />
                      </button>
                    </div>
                    {connection.description && (
                      <div className="conn-desc">{connection.description}</div>
                    )}
                    {testFor?.id === connection.id && (
                      <div className="test-inline">
                        <label className="field grow">
                          <span>Master passphrase</span>
                          <div className="input-with-icon password-wrap">
                            <span className="left-icon">
                              <Key width={14} height={14} />
                            </span>
                            <input
                              type="password"
                              value={testPassphrase}
                              autoFocus
                              autoComplete="off"
                              placeholder="Client-side encryption passphrase"
                              onChange={(e) =>
                                setTestPassphrase(e.target.value)
                              }
                              onKeyDown={(e) => {
                                if (e.key === 'Enter') void runSavedTest()
                                if (e.key === 'Escape') setTestFor(null)
                              }}
                            />
                          </div>
                        </label>
                        <button
                          className="primary"
                          onClick={(e) => {
                            e.stopPropagation()
                            void runSavedTest()
                          }}
                          disabled={
                            !testPassphrase ||
                            testingId === connection.id
                          }
                        >
                          {testingId === connection.id
                            ? 'Testing…'
                            : 'Run test'}
                        </button>
                        <button
                          onClick={(e) => {
                            e.stopPropagation()
                            setTestFor(null)
                          }}
                          disabled={testingId === connection.id}
                        >
                          Cancel
                        </button>
                      </div>
                    )}
                  </div>
                ))}
                {filtered.length === 0 && (
                  <div className="empty">
                    {connections.length === 0
                      ? 'No connections yet.'
                      : 'No connections match your filter.'}
                  </div>
                )}
              </div>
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
                onDelete={selected ? () => void remove(selected) : undefined}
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
