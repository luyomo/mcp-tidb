import type { Connection, ConnectionTestResult } from '../types'

export interface ConnectionFormState {
  db_name: string
  db_type: string
  endpoint: string
  port: string
  description: string
  user_name: string
  password: string
  user_description: string
  passphrase: string
  passphraseConfirm: string
}

export const emptyForm: ConnectionFormState = {
  db_name: '',
  db_type: 'tidb',
  endpoint: '',
  port: '4000',
  description: '',
  user_name: '',
  password: '',
  user_description: '',
  passphrase: '',
  passphraseConfirm: '',
}

export function connectionToForm(connection: Connection): ConnectionFormState {
  return {
    db_name: connection.db_name,
    db_type: connection.db_type,
    endpoint: connection.endpoint,
    port: String(connection.port),
    description: connection.description ?? '',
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
  busy: boolean
  testResult: ConnectionTestResult | null
}

export function ConnectionForm({
  mode,
  value,
  onChange,
  onSubmit,
  onCancel,
  onTest,
  busy,
  testResult,
}: Props) {
  const set = <K extends keyof ConnectionFormState>(
    key: K,
    next: ConnectionFormState[K],
  ) => onChange({ ...value, [key]: next })

  const passphraseMismatch =
    mode === 'create' &&
    value.passphrase.length > 0 &&
    value.passphrase !== value.passphraseConfirm

  return (
    <form
      className="card form"
      onSubmit={(event) => {
        event.preventDefault()
        onSubmit()
      }}
    >
      <h3>{mode === 'create' ? 'New connection' : `Edit connection`}</h3>

      <label>
        Database name
        <input
          value={value.db_name}
          onChange={(e) => set('db_name', e.target.value)}
          required
        />
      </label>

      <div className="row">
        <label className="grow">
          Endpoint (host)
          <input
            value={value.endpoint}
            onChange={(e) => set('endpoint', e.target.value)}
            required
          />
        </label>
        <label className="narrow">
          Port
          <input
            type="number"
            value={value.port}
            onChange={(e) => set('port', e.target.value)}
            required
          />
        </label>
      </div>

      <div className="row">
        <label className="grow">
          Database type
          <input
            value={value.db_type}
            onChange={(e) => set('db_type', e.target.value)}
          />
        </label>
        <label className="grow">
          Description
          <input
            value={value.description}
            onChange={(e) => set('description', e.target.value)}
          />
        </label>
      </div>

      {mode === 'create' && (
        <fieldset>
          <legend>Credential</legend>
          <label>
            User name
            <input
              value={value.user_name}
              onChange={(e) => set('user_name', e.target.value)}
              required
            />
          </label>
          <label>
            Password
            <input
              type="password"
              value={value.password}
              onChange={(e) => set('password', e.target.value)}
              required
            />
          </label>
          <label>
            Credential description
            <input
              value={value.user_description}
              onChange={(e) => set('user_description', e.target.value)}
            />
          </label>
          <label>
            Master passphrase
            <input
              type="password"
              value={value.passphrase}
              onChange={(e) => set('passphrase', e.target.value)}
              required
              title="One passphrase protects all your DB credentials. Remember it — it cannot be recovered."
            />
          </label>
          <label>
            Confirm passphrase
            <input
              type="password"
              value={value.passphraseConfirm}
              onChange={(e) => set('passphraseConfirm', e.target.value)}
              required
            />
          </label>
          {value.passphraseConfirm &&
            value.passphrase !== value.passphraseConfirm && (
              <p className="error">Passphrases do not match.</p>
            )}
          <p className="muted small">
            One passphrase protects all your DB credentials. It is used to
            derive an encryption key in your browser and is never sent to the
            server. <strong>If you forget it, stored credentials cannot be
            recovered.</strong>
          </p>
        </fieldset>
      )}

      {testResult && (
        <p className={testResult.ok ? 'ok' : 'error'}>
          {testResult.ok
            ? `Connection OK${testResult.server_version ? ` — ${testResult.server_version}` : ''}`
            : testResult.message}
        </p>
      )}

      <div className="actions">
        {mode === 'create' && (
          <button type="button" onClick={onTest} disabled={busy}>
            Test connection
          </button>
        )}
        <button type="button" onClick={onCancel} disabled={busy}>
          Cancel
        </button>
        <button className="primary" type="submit" disabled={busy || passphraseMismatch}>
          {busy ? 'Saving…' : mode === 'create' ? 'Create' : 'Save'}
        </button>
      </div>
    </form>
  )
}
