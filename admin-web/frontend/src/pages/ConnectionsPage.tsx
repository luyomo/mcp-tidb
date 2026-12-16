import { lazy, Suspense, useCallback, useEffect, useState } from 'react'
import { useAuth } from 'react-oidc-context'
import { api } from '../api/client'
import { rememberReturnTo } from '../auth/config'
import { useApiErrorHandler, useMfaVerified } from '../auth/mfa'
import {
  ConnectionForm,
  connectionToForm,
  emptyForm,
  type ConnectionFormState,
} from '../components/ConnectionForm'
import { UserPanel } from '../components/UserPanel'
import { ApiKeyPanel } from '../components/ApiKeyPanel'
import { UnlockPanel } from '../components/UnlockPanel'
import { PassphrasePanel } from '../components/PassphrasePanel'
import { SecretInput } from '../components/SecretInput'
import { deriveKUser } from '../crypto/kdf'
import type { Connection, ConnectionTestResult, PrivateEndpoint } from '../types'
import {
  AlertTriangle,
  Copy,
  Database,
  Key,
  KeyRound,
  Lock,
  LogOut,
  MessageCircle,
  Refresh,
  Plus,
  Search,
  ShieldCheck,
  X,
  Zap,
} from '../components/icons'

// The assistant-ui runtime is large; keep it out of the initial bundle.
const ChatPanel = lazy(() =>
  import('../components/ChatPanel').then((m) => ({ default: m.ChatPanel })),
)

type Mode = 'idle' | 'create' | 'edit'

interface SavedTestState {
  name: string
  result: ConnectionTestResult
  latencyMs: number
  at: Date
}

interface ConnectionsPageProps {
  onNavigateToPrivateEndpoints?: () => void
}

export function ConnectionsPage({ onNavigateToPrivateEndpoints }: ConnectionsPageProps = {}) {
  const { user, signinRedirect, signoutRedirect } = useAuth()
  const token = user?.access_token ?? ''
  const mfaVerified = useMfaVerified()

  const [connections, setConnections] = useState<Connection[]>([])
  const [siteRegion, setSiteRegion] = useState('')
  const [privateEndpointsEnabled, setPrivateEndpointsEnabled] = useState(false)
  const [privateEndpoints, setPrivateEndpoints] = useState<PrivateEndpoint[]>([])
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
  const [passphraseOpen, setPassphraseOpen] = useState(false)
  const [apiKeysOpen, setApiKeysOpen] = useState(false)
  const [chatOpen, setChatOpen] = useState(false)

  const onUnauthorized = useCallback(() => {
    void signinRedirect()
  }, [signinRedirect])

  const reauthenticateUnlock = useCallback(async () => {
    // A popup opened here (after Argon2 derivation + a failed API call) is
    // outside the original click's user activation, so browsers block it. Use a
    // full-page redirect with max_age=0 to force a fresh interactive login;
    // rememberReturnTo() keeps the ?unlock=1&user_ids=... deep link, and the
    // user resubmits after the redirect.
    rememberReturnTo()
    await signinRedirect({ extraQueryParams: { max_age: '0' } })
    return ''
  }, [signinRedirect])

  const { handleError, needsSignIn, signInAgain } = useApiErrorHandler(
    onUnauthorized,
    setError,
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

  useEffect(() => {
    if (!token) return
    let cancelled = false
    api
      .getConfig(token)
      .then(({ region, private_endpoints_enabled }) => {
        if (cancelled) return
        setSiteRegion(region)
        setPrivateEndpointsEnabled(private_endpoints_enabled)
      })
      .catch(() => {
        /* Region display is informational; the API remains usable. */
      })
    return () => {
      cancelled = true
    }
  }, [token])

  const loadPrivateEndpoints = useCallback(async () => {
    if (!token || !privateEndpointsEnabled) return
    try {
      setPrivateEndpoints(await api.listPrivateEndpoints(token))
    } catch (err) {
      handleError(err)
    }
  }, [token, privateEndpointsEnabled, handleError])

  useEffect(() => {
    void loadPrivateEndpoints()
  }, [loadPrivateEndpoints])

  const readyEndpoints = privateEndpoints.filter((pe) => pe.state === 'ready')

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
          cluster_name: form.cluster_name,
          db_name: form.db_name,
          db_type: form.db_type,
          endpoint: form.endpoint,
          port,
          description: form.description,
          is_public: form.is_public,
          private_endpoint_id: form.private_endpoint_id,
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
          cluster_name: form.cluster_name,
          db_name: form.db_name,
          db_type: form.db_type,
          endpoint: form.endpoint,
          port,
          description: form.description,
          is_public: form.is_public,
          private_endpoint_id: form.private_endpoint_id,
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
        `Delete cluster "${connection.cluster_name || connection.db_name}" and its credentials?`,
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
      (c.cluster_name ?? '').toLowerCase().includes(q) ||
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
        <span className="pill">Region: {siteRegion || 'Loading…'}</span>
        <div className="spacer" />
        <button
          onClick={() => setChatOpen((v) => !v)}
          title="Ask about your connections and keys (read-only)"
        >
          <MessageCircle width={15} height={15} /> Ask
        </button>
        <button
          onClick={() => setUnlockOpen((v) => !v)}
          title="View keys and manage their unlock state on the MCP server"
        >
          <Key width={15} height={15} /> Keys &amp; unlock
        </button>
        <button
          onClick={() => setApiKeysOpen((v) => !v)}
          title="Store and manage generic API keys (a second credential type)"
        >
          <KeyRound width={15} height={15} /> API keys
        </button>
        <button
          onClick={() => setPassphraseOpen((v) => !v)}
          title="Change or reset your master passphrase"
        >
          <Lock width={15} height={15} /> Passphrase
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
        <UnlockPanel
          token={token}
          onUnauthorized={onUnauthorized}
          reauthenticate={reauthenticateUnlock}
        />
      )}

      {chatOpen && (
        <Suspense fallback={<div className="card chat-panel" />}>
          <ChatPanel token={token} onUnauthorized={onUnauthorized} />
        </Suspense>
      )}

      {passphraseOpen && (
        <PassphrasePanel token={token} onUnauthorized={onUnauthorized} />
      )}

      {apiKeysOpen && (
        <ApiKeyPanel token={token} onUnauthorized={onUnauthorized} />
      )}

      {error && (
        <div className="banner error">
          <span className="dot" />
          <span className="text">{error}</span>
          {needsSignIn && (
            <span className="meta">
              <button type="button" className="ghost" onClick={signInAgain}>
                Sign in again
              </button>
            </span>
          )}
        </div>
      )}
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
                <h3>Clusters</h3>
                <span className="badge count">{connections.length}</span>
              </div>
              <div className="actions">
                {privateEndpointsEnabled && onNavigateToPrivateEndpoints && (
                  <button onClick={onNavigateToPrivateEndpoints}>
                    <ShieldCheck width={14} height={14} /> Private endpoints
                  </button>
                )}
                <button onClick={() => void load()} disabled={loading}>
                  <Refresh width={14} height={14} /> Refresh
                </button>
                <button className="primary" onClick={startCreate}>
                  <Plus width={14} height={14} /> New cluster
                </button>
              </div>
            </div>

            <div className="search">
              <span className="search-icon">
                <Search width={15} height={15} />
              </span>
              <input
                placeholder="Filter by cluster, database, host, or description…"
                value={filter}
                onChange={(e) => setFilter(e.target.value)}
              />
            </div>

            {loading ? (
              <p className="muted">Loading…</p>
            ) : (
              <div className="conn-list">
                <div className="conn-head">
                  <span>Cluster · Target endpoint</span>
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
                        {connection.cluster_name || connection.db_name}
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
                        {connection.cluster_name ? `${connection.db_name} · ` : ''}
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
                    {connection.description ? (
                      <div className="conn-desc">{connection.description}</div>
                    ) : (
                      <div className="conn-desc">
                        <span className="pill warn">
                          <AlertTriangle width={12} height={12} /> No description
                        </span>
                      </div>
                    )}
                    {testFor?.id === connection.id && (
                      <div className="test-inline">
                        <label className="field grow">
                          <span>Master passphrase</span>
                          <div className="input-with-icon password-wrap">
                            <span className="left-icon">
                              <Key width={14} height={14} />
                            </span>
                            <SecretInput
                              type="password"
                              value={testPassphrase}
                              autoFocus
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
                      ? 'No clusters yet.'
                      : 'No clusters match your filter.'}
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
                privateEndpoints={readyEndpoints}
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
              Select a cluster, or create a new one.
            </div>
          )}
        </section>
      </div>
    </div>
  )
}
