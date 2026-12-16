import { useState } from 'react'
import type { Connection, ConnectionTestResult, PrivateEndpoint } from '../types'
import { AlertTriangle, Database, Eye, EyeOff, Key, Save, Trash } from './icons'
import { SecretInput } from './SecretInput'

export interface ConnectionFormState {
  cluster_name: string
  db_name: string
  db_type: string
  endpoint: string
  port: string
  description: string
  is_public: boolean
  private_endpoint_id: number | null
  user_name: string
  password: string
  user_description: string
  passphrase: string
  passphraseConfirm: string
}

export const emptyForm: ConnectionFormState = {
  cluster_name: '',
  db_name: '',
  db_type: 'tidb',
  endpoint: '',
  port: '4000',
  description: '',
  is_public: false,
  private_endpoint_id: null,
  user_name: '',
  password: '',
  user_description: '',
  passphrase: '',
  passphraseConfirm: '',
}

export function connectionToForm(connection: Connection): ConnectionFormState {
  return {
    cluster_name: connection.cluster_name ?? '',
    db_name: connection.db_name,
    db_type: connection.db_type,
    endpoint: connection.endpoint,
    port: String(connection.port),
    description: connection.description ?? '',
    is_public: connection.is_public,
    private_endpoint_id: connection.private_endpoint_id ?? null,
    user_name: '',
    password: '',
    user_description: '',
    passphrase: '',
    passphraseConfirm: '',
  }
}

interface Props {
  mode: 'create' | 'edit'
  value: ConnectionFormState
  onChange: (next: ConnectionFormState) => void
  onSubmit: () => void
  onCancel: () => void
  onTest: () => void
  onDelete?: () => void
  busy: boolean
  testResult: ConnectionTestResult | null
  /** Ready private endpoints available for the Network select. */
  privateEndpoints: PrivateEndpoint[]
}

function PasswordField({
  label,
  value,
  onChange,
  placeholder,
  required,
}: {
  label: string
  value: string
  onChange: (v: string) => void
  placeholder?: string
  required?: boolean
}) {
  const [show, setShow] = useState(false)
  return (
    <label className="field">
      <span>{label}</span>
      <div className="password-wrap">
        <SecretInput
          type={show ? 'text' : 'password'}
          value={value}
          onChange={(e) => onChange(e.target.value)}
          placeholder={placeholder}
          required={required}
        />
        <button
          type="button"
          className="toggle-visibility"
          onClick={() => setShow((s) => !s)}
          aria-label={show ? 'Hide password' : 'Show password'}
          tabIndex={-1}
        >
          {show ? <EyeOff width={15} height={15} /> : <Eye width={15} height={15} />}
        </button>
      </div>
    </label>
  )
}

export function ConnectionForm({
  mode,
  value,
  onChange,
  onSubmit,
  onCancel,
  onTest,
  onDelete,
  busy,
  testResult,
  privateEndpoints,
}: Props) {
  const set = <K extends keyof ConnectionFormState>(
    key: K,
    next: ConnectionFormState[K],
  ) => onChange({ ...value, [key]: next })

  const passphraseMismatch =
    mode === 'create' &&
    value.passphrase.length > 0 &&
    value.passphrase !== value.passphraseConfirm

  const usingPrivateEndpoint = value.private_endpoint_id !== null
  const selectedEndpoint = privateEndpoints.find(
    (pe) => pe.id === value.private_endpoint_id,
  )

  const handleNetworkChange = (peId: number | null) => {
    if (peId === null) {
      onChange({ ...value, private_endpoint_id: null, is_public: true })
      return
    }
    const pe = privateEndpoints.find((p) => p.id === peId)
    const host = pe?.private_dns_names?.[0] ?? ''
    onChange({
      ...value,
      private_endpoint_id: peId,
      is_public: false,
      endpoint: value.endpoint || host,
    })
  }

  return (
    <form
      className="card"
      onSubmit={(event) => {
        event.preventDefault()
        onSubmit()
      }}
    >
      <div className="card-head">
        <div className="meta">
          <Database width={17} height={17} style={{ color: 'var(--primary)' }} />
          <h3>{mode === 'create' ? 'New cluster' : 'Edit cluster'}</h3>
        </div>
        {mode === 'edit' && onDelete && (
          <button
            type="button"
            className="danger"
            onClick={onDelete}
            disabled={busy}
          >
            <Trash width={14} height={14} /> Delete cluster
          </button>
        )}
      </div>

      <div className="form-grid">
        <label className="field">
          <span>Cluster name</span>
          <input
            value={value.cluster_name}
            onChange={(e) => set('cluster_name', e.target.value)}
            placeholder="e.g. prod-tidb-01 (optional)"
          />
        </label>

        <label className="field">
          <span>Database name</span>
          <input
            value={value.db_name}
            onChange={(e) => set('db_name', e.target.value)}
            required
          />
        </label>

        <label className="field">
          <span>Database type</span>
          <select
            value={value.db_type}
            onChange={(e) => set('db_type', e.target.value)}
          >
            <option value="tidb">tidb</option>
            <option value="mysql">mysql</option>
          </select>
        </label>

        <label className="field">
          <span>Endpoint (host)</span>
          <input
            value={value.endpoint}
            onChange={(e) => set('endpoint', e.target.value)}
            required
          />
        </label>

        <label className="field">
          <span>Port</span>
          <input
            type="number"
            value={value.port}
            onChange={(e) => set('port', e.target.value)}
            required
          />
        </label>

        {privateEndpoints.length > 0 ? (
          <label
            className="field"
            title="Reach the cluster over AWS PrivateLink or the public internet."
          >
            <span>Network</span>
            <select
              value={value.private_endpoint_id ?? ''}
              onChange={(e) =>
                handleNetworkChange(
                  e.target.value === '' ? null : Number(e.target.value),
                )
              }
            >
              <option value="">Public (internet)</option>
              {privateEndpoints.map((pe) => (
                <option key={pe.id} value={pe.id}>
                  {pe.display_name}
                  {pe.kind === 'shared_starter' ? ' (shared starter)' : ''}
                </option>
              ))}
            </select>
            {usingPrivateEndpoint && selectedEndpoint && (
              <span className="hint">
                Host must match one of:{' '}
                {selectedEndpoint.private_dns_names.join(', ')}
              </span>
            )}
          </label>
        ) : (
          <label
            className="field"
            title="A public endpoint is reachable from any region; private endpoints are bound to this site's region."
          >
            <span>Public endpoint</span>
            <input
              type="checkbox"
              checked={value.is_public}
              onChange={(e) => set('is_public', e.target.checked)}
              style={{ alignSelf: 'flex-start' }}
            />
          </label>
        )}

        <label className="field full">
          <span>
            Description
            {!value.description && (
              <span className="pill warn">
                <AlertTriangle width={12} height={12} /> No description
              </span>
            )}
          </span>
          <input
            value={value.description}
            onChange={(e) => set('description', e.target.value)}
            placeholder="e.g. read-only reporting for the yomo quiz dev cluster"
          />
          <span className="hint">
            The MCP server matches this text to pick the right connection, so a
            clear description helps it choose correctly.
          </span>
        </label>
      </div>

      {mode === 'create' && (
        <>
          <div className="section-label">Credential</div>
          <div className="form-grid">
            <label className="field">
              <span>Username</span>
              <input
                value={value.user_name}
                onChange={(e) => set('user_name', e.target.value)}
                placeholder="e.g. 3zbmBbveDMxFE8A.mcp_rw"
                required
              />
            </label>
            <PasswordField
              label="Password"
              value={value.password}
              onChange={(v) => set('password', v)}
              placeholder="Database user password"
              required
            />
            <label className="field">
              <span>Master passphrase</span>
              <div className="input-with-icon password-wrap">
                <span className="left-icon">
                  <Key width={14} height={14} />
                </span>
                <SecretInput
                  type="password"
                  value={value.passphrase}
                  onChange={(e) => set('passphrase', e.target.value)}
                  placeholder="Client-side encryption passphrase"
                  required
                />
              </div>
            </label>
            <label className="field">
              <span>
                Description
                {!value.user_description && (
                  <span className="pill warn">
                    <AlertTriangle width={12} height={12} /> No description
                  </span>
                )}
              </span>
              <input
                value={value.user_description}
                onChange={(e) => set('user_description', e.target.value)}
                placeholder="e.g. read-only reporting for the yomo quiz dev cluster"
              />
              <span className="hint">
                Describe this database user and its cluster so the MCP server can
                pick the right one.
              </span>
            </label>
            <label className="field full">
              <span>Confirm passphrase</span>
              <SecretInput
                type="password"
                value={value.passphraseConfirm}
                onChange={(e) => set('passphraseConfirm', e.target.value)}
                placeholder="Re-enter master passphrase"
                required
              />
            </label>
            {passphraseMismatch && (
              <p className="error full" style={{ margin: 0 }}>
                Passphrases do not match.
              </p>
            )}
          </div>

          <div className="warning">
            <Key width={16} height={16} className="warn-icon" />
            <span>
              One passphrase protects all your DB credentials. It is used to
              derive an encryption key in your browser and is never sent to the
              server. <strong>If you forget it, stored credentials cannot be
              recovered.</strong>
            </span>
          </div>

          {testResult && (
            <p className={testResult.ok ? 'ok' : 'error'} style={{ marginTop: 12 }}>
              {testResult.ok
                ? `Connection OK${testResult.server_version ? ` — ${testResult.server_version}` : ''}`
                : testResult.message}
            </p>
          )}
        </>
      )}

      {mode === 'edit' && testResult && (
        <p className={testResult.ok ? 'ok' : 'error'} style={{ marginTop: 12 }}>
          {testResult.ok
            ? `Connection OK${testResult.server_version ? ` — ${testResult.server_version}` : ''}`
            : testResult.message}
        </p>
      )}

      <div className="form-actions">
        {mode === 'create' && (
          <button type="button" onClick={onTest} disabled={busy}>
            Test connection
          </button>
        )}
        <button type="button" onClick={onCancel} disabled={busy}>
          Cancel
        </button>
        <button
          className="primary"
          type="submit"
          disabled={busy || passphraseMismatch}
        >
          <Save width={14} height={14} />
          {busy ? 'Saving…' : mode === 'create' ? 'Create' : 'Save changes'}
        </button>
      </div>
    </form>
  )
}
