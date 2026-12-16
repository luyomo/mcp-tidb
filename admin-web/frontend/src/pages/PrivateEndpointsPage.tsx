import { useCallback, useEffect, useMemo, useState } from 'react'
import { useAuth } from 'react-oidc-context'
import { api } from '../api/client'
import { useApiErrorHandler } from '../auth/mfa'
import { PrivateEndpointForm } from '../components/PrivateEndpointForm'
import {
  AlertTriangle,
  ArrowLeft,
  Copy,
  Plus,
  Refresh,
  Trash,
} from '../components/icons'
import type {
  PrivateEndpoint,
  PrivateEndpointCreatePayload,
  PrivateEndpointOptions,
} from '../types'

const POLL_MS = 10_000

interface Props {
  onBack: () => void
}

const STATE_STYLES: Record<string, string> = {
  requested: 'badge',
  validating: 'badge',
  creating: 'badge',
  pending_acceptance: 'badge',
  enabling_dns: 'badge',
  ready: 'badge ok',
  rejected: 'badge error',
  failed: 'badge error',
  expired: 'badge error',
  delete_requested: 'badge',
  deleting: 'badge',
  deleted: 'badge',
}

const NON_FINAL_STATES = new Set([
  'requested',
  'validating',
  'creating',
  'pending_acceptance',
  'enabling_dns',
  'delete_requested',
  'deleting',
])

// DELETE is accepted only from these states (mirrors the backend, PE5).
const DELETABLE_STATES = new Set([
  'requested',
  'pending_acceptance',
  'ready',
  'failed',
  'rejected',
  'expired',
])

function copyText(text: string) {
  void navigator.clipboard.writeText(text)
}

export function PrivateEndpointsPage({ onBack }: Props) {
  const { user } = useAuth()
  const token = user?.access_token ?? ''

  const onUnauthorized = useCallback(() => undefined, [])
  const [error, setError] = useState<string | null>(null)
  const { handleError } = useApiErrorHandler(onUnauthorized, setError)

  const [endpoints, setEndpoints] = useState<PrivateEndpoint[]>([])
  const [options, setOptions] = useState<PrivateEndpointOptions | null>(null)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [showForm, setShowForm] = useState(false)
  const [copiedId, setCopiedId] = useState<string | null>(null)

  const load = useCallback(async () => {
    if (!token) return
    try {
      const [list, opts] = await Promise.all([
        api.listPrivateEndpoints(token),
        api.getPrivateEndpointOptions(token),
      ])
      setEndpoints(list)
      setOptions(opts)
      setError(null)
    } catch (err) {
      handleError(err)
    } finally {
      setLoading(false)
    }
  }, [token, handleError])

  useEffect(() => {
    void load()
  }, [load])

  const hasNonFinal = useMemo(
    () => endpoints.some((pe) => NON_FINAL_STATES.has(pe.state)),
    [endpoints],
  )

  useEffect(() => {
    if (!hasNonFinal) return
    const timer = window.setInterval(() => void load(), POLL_MS)
    return () => window.clearInterval(timer)
  }, [hasNonFinal, load])

  const create = async (payload: PrivateEndpointCreatePayload) => {
    setBusy(true)
    setError(null)
    try {
      await api.createPrivateEndpoint(token, payload)
      setShowForm(false)
      await load()
    } catch (err) {
      handleError(err)
    } finally {
      setBusy(false)
    }
  }

  const remove = async (pe: PrivateEndpoint) => {
    if (
      !window.confirm(
        `Delete private endpoint "${pe.display_name}"? This will fail if it is still in use by a connection.`,
      )
    ) {
      return
    }
    setBusy(true)
    setError(null)
    try {
      await api.deletePrivateEndpoint(token, pe.id)
      await load()
    } catch (err) {
      handleError(err)
    } finally {
      setBusy(false)
    }
  }

  const sorted = useMemo(() => {
    const arr = [...endpoints]
    arr.sort((a, b) => {
      if (a.kind === 'shared_starter' && b.kind !== 'shared_starter') return -1
      if (b.kind === 'shared_starter' && a.kind !== 'shared_starter') return 1
      return a.id - b.id
    })
    return arr
  }, [endpoints])

  const handleCopy = (text: string, key: string) => {
    copyText(text)
    setCopiedId(key)
    window.setTimeout(() => setCopiedId((c) => (c === key ? null : c)), 1500)
  }

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          <button className="link-btn" onClick={onBack}>
            <ArrowLeft width={16} height={16} /> Clusters
          </button>
          <span className="sep">/</span>
          <h1>Private endpoints</h1>
        </div>
      </header>

      <div className="layout">
        <section className="col">
          {error && (
            <div className="banner error">
              <AlertTriangle width={16} height={16} /> {error}
            </div>
          )}

          <div className="card">
            <div className="card-head">
              <div className="meta">
                <h3>Endpoints</h3>
                <span className="badge count">{endpoints.length}</span>
              </div>
              <div className="actions">
                <button onClick={() => void load()} disabled={loading}>
                  <Refresh width={14} height={14} /> Refresh
                </button>
                <button
                  className="primary"
                  onClick={() => setShowForm((s) => !s)}
                  disabled={busy}
                >
                  <Plus width={14} height={14} /> New endpoint
                </button>
              </div>
            </div>

            {options && (
              <p className="hint" style={{ padding: '0 16px 12px' }}>
                Region: <strong>{options.region}</strong> · Plan:{' '}
                <strong>{options.plan}</strong> · Dedicated usage:{' '}
                <strong>
                  {options.used}/{options.limit}
                </strong>
              </p>
            )}

            {showForm && options && (
              <div style={{ padding: '0 16px 16px' }}>
                <PrivateEndpointForm
                  options={options}
                  onSubmit={create}
                  onCancel={() => setShowForm(false)}
                  busy={busy}
                />
              </div>
            )}

            {loading ? (
              <p className="muted" style={{ padding: '16px' }}>
                Loading…
              </p>
            ) : sorted.length === 0 ? (
              <p className="muted" style={{ padding: '16px' }}>
                No private endpoints. Request one above to connect clusters over
                AWS PrivateLink.
              </p>
            ) : (
              <ul className="endpoint-list">
                {sorted.map((pe) => (
                  <li key={pe.id} className="endpoint-item">
                    <div className="endpoint-head">
                      <div className="meta">
                        <strong>{pe.display_name}</strong>
                        <span className={STATE_STYLES[pe.state] ?? 'badge'}>
                          {pe.state}
                        </span>
                        {pe.kind === 'shared_starter' && (
                          <span className="badge">shared starter</span>
                        )}
                      </div>
                      <div className="actions">
                        {pe.kind !== 'shared_starter' && (
                          <button
                            className="danger"
                            onClick={() => void remove(pe)}
                            disabled={busy || !DELETABLE_STATES.has(pe.state)}
                            title={
                              pe.used_by > 0
                                ? 'Cannot delete while in use'
                                : !DELETABLE_STATES.has(pe.state)
                                  ? `Cannot delete an endpoint in state '${pe.state}'`
                                  : 'Delete endpoint'
                            }
                          >
                            <Trash width={14} height={14} />
                          </button>
                        )}
                      </div>
                    </div>

                    <dl className="endpoint-meta">
                      <div>
                        <dt>Type</dt>
                        <dd>{pe.cluster_type}</dd>
                      </div>
                      <div>
                        <dt>VPC endpoint ID</dt>
                        <dd>
                          {pe.vpce_id ? (
                            <button
                              className="link-btn mono"
                              onClick={() =>
                                handleCopy(pe.vpce_id!, `vpce-${pe.id}`)
                              }
                              title="Copy"
                            >
                              {copiedId === `vpce-${pe.id}` ? 'Copied!' : pe.vpce_id}
                              <Copy width={12} height={12} />
                            </button>
                          ) : (
                            <span className="muted">—</span>
                          )}
                        </dd>
                      </div>
                      <div>
                        <dt>Private DNS</dt>
                        <dd>
                          {pe.private_dns_names.length > 0 ? (
                            <ul className="dns-list">
                              {pe.private_dns_names.map((dns) => (
                                <li key={dns}>
                                  <button
                                    className="link-btn mono"
                                    onClick={() =>
                                      handleCopy(dns, `dns-${pe.id}-${dns}`)
                                    }
                                    title="Copy"
                                  >
                                    {copiedId === `dns-${pe.id}-${dns}`
                                      ? 'Copied!'
                                      : dns}
                                    <Copy width={12} height={12} />
                                  </button>
                                </li>
                              ))}
                            </ul>
                          ) : (
                            <span className="muted">—</span>
                          )}
                        </dd>
                      </div>
                      <div>
                        <dt>Used by</dt>
                        <dd>{pe.used_by} connection(s)</dd>
                      </div>
                      {pe.error_message && (
                        <div className="full">
                          <dt>Error</dt>
                          <dd className="error">{pe.error_message}</dd>
                        </div>
                      )}
                    </dl>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </section>
      </div>
    </div>
  )
}
