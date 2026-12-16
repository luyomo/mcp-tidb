import { useState } from 'react'
import type { PrivateEndpointCreatePayload, PrivateEndpointOptions } from '../types'
import { Plus, X } from './icons'

export interface PrivateEndpointFormState {
  display_name: string
  cluster_type: string
  service_name: string
}

export const emptyEndpointForm: PrivateEndpointFormState = {
  display_name: '',
  cluster_type: 'dedicated',
  service_name: '',
}

interface Props {
  options: PrivateEndpointOptions
  onSubmit: (payload: PrivateEndpointCreatePayload) => void
  onCancel: () => void
  busy: boolean
}

export function PrivateEndpointForm({
  options,
  onSubmit,
  onCancel,
  busy,
}: Props) {
  const [form, setForm] = useState<PrivateEndpointFormState>(emptyEndpointForm)

  const set = <K extends keyof PrivateEndpointFormState>(
    key: K,
    next: PrivateEndpointFormState[K],
  ) => setForm((f) => ({ ...f, [key]: next }))

  const atLimit = options.used >= options.limit
  const canSubmit =
    !busy &&
    !atLimit &&
    form.display_name.trim().length > 0 &&
    form.service_name.trim().length > 0

  const handleSubmit = (event: React.FormEvent) => {
    event.preventDefault()
    if (!canSubmit) return
    onSubmit({
      display_name: form.display_name.trim(),
      cluster_type: form.cluster_type,
      service_name: form.service_name.trim(),
    })
  }

  const clusterTypes = options.allowed_cluster_types.length
    ? options.allowed_cluster_types
    : ['essential', 'dedicated', 'premium']

  return (
    <form className="card" onSubmit={handleSubmit}>
      <div className="card-head">
        <div className="meta">
          <h3>Request a private endpoint</h3>
        </div>
        <button type="button" className="icon-only" onClick={onCancel} aria-label="Close">
          <X width={16} height={16} />
        </button>
      </div>

      <div className="form-grid">
        <label className="field">
          <span>Display name</span>
          <input
            value={form.display_name}
            onChange={(e) => set('display_name', e.target.value)}
            placeholder="e.g. prod-tidb-private"
            required
          />
        </label>

        <label className="field">
          <span>Cluster type</span>
          <select
            value={form.cluster_type}
            onChange={(e) => set('cluster_type', e.target.value)}
          >
            {clusterTypes.map((ct) => (
              <option key={ct} value={ct}>
                {ct}
              </option>
            ))}
          </select>
        </label>

        <label className="field full">
          <span>VPC endpoint service name</span>
          <input
            value={form.service_name}
            onChange={(e) => set('service_name', e.target.value)}
            placeholder={`com.amazonaws.vpce.${options.region}.vpce-svc-…`}
            required
          />
          <span className="hint">
            The endpoint service name from your TiDB Cloud cluster's private
            endpoint settings, scoped to this site's region ({options.region}).
          </span>
        </label>
      </div>

      <p className="hint" style={{ marginTop: 12 }}>
        Plan usage: <strong>{options.used}</strong> of {options.limit} dedicated
        endpoints used.
      </p>

      {atLimit && (
        <p className="error" style={{ margin: '8px 0 0' }}>
          You have reached your plan's dedicated endpoint limit. Delete an
          existing endpoint before creating a new one.
        </p>
      )}

      <div className="form-actions">
        <button type="button" onClick={onCancel} disabled={busy}>
          Cancel
        </button>
        <button className="primary" type="submit" disabled={!canSubmit}>
          <Plus width={14} height={14} />
          {busy ? 'Requesting…' : 'Request endpoint'}
        </button>
      </div>
    </form>
  )
}
