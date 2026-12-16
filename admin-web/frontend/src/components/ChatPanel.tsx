import { useEffect, useMemo, useRef, useState } from 'react'
import {
  AuiIf,
  AssistantRuntimeProvider,
  ComposerPrimitive,
  ErrorPrimitive,
  MessagePartPrimitive,
  MessagePrimitive,
  ThreadPrimitive,
} from '@assistant-ui/react'
import { HttpAgent, type RunAgentInput } from '@ag-ui/client'
import {
  useAgUiInterrupts,
  useAgUiRuntime,
  useAgUiSubmitInterruptResponses,
  type AgUiInterrupt,
} from '@assistant-ui/react-ag-ui'
import { api, ApiError } from '../api/client'
import { guardUnauthorized, useApiErrorHandler, useSignInAgain } from '../auth/mfa'
import { deriveKUser } from '../crypto/kdf'
import { SecretInput } from './SecretInput'
import { Eye, EyeOff, Key, MessageCircle, X } from './icons'

interface Props {
  token: string
  onUnauthorized: () => void
}

/** Reason the backend puts on the unlock interrupt (mirrors `chat.py`). */
const PASSPHRASE_REASON = 'passphrase_required'

/**
 * `HttpAgent` that attaches the *current* OIDC bearer token to every run.
 *
 * The runtime protocol carries no auth, so the token rides as a header. We
 * override `requestInit` (the documented seam) instead of the static `headers`
 * config, so a silently-renewed token is picked up on the next run without
 * rebuilding the agent. A 401 on the stream is reported to `onUnauthorized` —
 * which applies the R25/R30 redirect guard, not a bare redirect — so the stream
 * does not start a login loop either.
 */
class AuthedHttpAgent extends HttpAgent {
  private readonly getToken: () => string

  constructor(
    url: string,
    getToken: () => string,
    onUnauthorized: (err: unknown) => void,
  ) {
    super({
      url,
      fetch: (input, init) =>
        fetch(input, init).then((response) => {
          if (response.status === 401) {
            onUnauthorized(
              new ApiError(response.status, response.statusText || 'Unauthorized'),
            )
          }
          return response
        }),
    })
    this.getToken = getToken
  }

  protected override requestInit(input: RunAgentInput): RequestInit {
    const init = super.requestInit(input)
    return {
      ...init,
      headers: {
        ...(init.headers as Record<string, string>),
        Authorization: `Bearer ${this.getToken()}`,
      },
    }
  }
}

/** A text part; renders from part context, ignoring the props `Parts` passes. */
function ChatText() {
  return (
    <p className="chat-text">
      <MessagePartPrimitive.Text smooth={false} />
      <MessagePartPrimitive.InProgress>
        <span className="chat-typing">●</span>
      </MessagePartPrimitive.InProgress>
    </p>
  )
}

function UserMessage() {
  return (
    <MessagePrimitive.Root className="chat-msg chat-msg-user">
      <MessagePrimitive.Parts components={{ Text: ChatText }} />
    </MessagePrimitive.Root>
  )
}

function AssistantMessage() {
  return (
    <MessagePrimitive.Root className="chat-msg chat-msg-assistant">
      <MessagePrimitive.Parts components={{ Text: ChatText }} />
      <MessagePrimitive.Error>
        <p className="chat-error">
          <ErrorPrimitive.Message />
        </p>
      </MessagePrimitive.Error>
    </MessagePrimitive.Root>
  )
}

/**
 * Passphrase modal, driven by the AG-UI `passphrase_required` interrupt.
 *
 * When the assistant calls the client-side `request_unlock_passphrase` tool the
 * run ends on an interrupt. The trusted UI (this component) collects the
 * master passphrase, derives `K_user` locally with Argon2id, and performs the
 * unlock through the normal REST API. Only the *result* is submitted back as
 * the interrupt's answer, so the passphrase never reaches the model or the AG-UI
 * protocol.
 */
function PassphraseInterruptModal({ token, onUnauthorized }: Props) {
  const interrupts = useAgUiInterrupts()
  const interrupt = interrupts.find((i) => i.reason === PASSPHRASE_REASON)

  if (!interrupt) {
    return null
  }
  // Keyed by interrupt id: a fresh answer is a fresh mount, so no stale secret
  // (or error) is carried over from a previous prompt.
  return (
    <UnlockPrompt
      key={interrupt.id}
      token={token}
      onUnauthorized={onUnauthorized}
      interrupt={interrupt}
    />
  )
}

/** The passphrase form for one pending interrupt. */
function UnlockPrompt({
  token,
  onUnauthorized,
  interrupt,
}: Props & { interrupt: AgUiInterrupt }) {
  const submitResponses = useAgUiSubmitInterruptResponses()

  const [passphrase, setPassphrase] = useState('')
  const [showPass, setShowPass] = useState(false)
  const [busy, setBusy] = useState(false)
  const [phase, setPhase] = useState('')
  const [error, setError] = useState<string | null>(null)
  const { handleError, needsSignIn, signInAgain } = useApiErrorHandler(
    onUnauthorized,
    setError,
  )

  const metadata = (interrupt.metadata ?? {}) as Record<string, unknown>
  const userIds = Array.isArray(metadata.user_ids)
    ? (metadata.user_ids as number[])
    : undefined
  const ttlSeconds =
    typeof metadata.ttl_seconds === 'number' ? metadata.ttl_seconds : undefined

  const runUnlock = async () => {
    if (busy || !passphrase) return
    setBusy(true)
    setError(null)
    setPhase('Deriving key…')
    try {
      const { argon2_salt } = await api.argon2Salt(token)
      const kUser = await deriveKUser(passphrase, argon2_salt)
      setPhase('Unlocking…')
      const result = await api.unlock(token, kUser, userIds, ttlSeconds)
      setPassphrase('')
      // Hand the *result* back: the server turns it into the tool result.
      await submitResponses([
        { interruptId: interrupt.id, status: 'resolved', payload: result },
      ])
    } catch (err) {
      handleError(err)
      setPhase('')
      setBusy(false)
    }
  }

  const cancel = async () => {
    if (busy) return
    setBusy(true)
    setError(null)
    try {
      await submitResponses([{ interruptId: interrupt.id, status: 'cancelled' }])
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
      setBusy(false)
    }
  }

  return (
    <div className="modal-overlay" role="dialog" aria-modal="true">
      <div className="modal">
        <div className="modal-head">
          <div className="meta">
            <Key width={17} height={17} style={{ color: 'var(--accent)' }} />
            <h3>Unlock credential</h3>
          </div>
          <button
            className="icon-btn"
            onClick={() => void cancel()}
            disabled={busy}
            aria-label="Cancel"
          >
            <X width={15} height={15} />
          </button>
        </div>

        <div className="modal-body">
          <p className="muted small">
            {interrupt.message ??
              'Enter your master passphrase to unlock the requested credential(s).'}
          </p>

          <label className="field grow">
            <span>Master passphrase</span>
            <div className="input-with-icon password-wrap">
              <span className="left-icon">
                <Key width={14} height={14} />
              </span>
              <SecretInput
                type={showPass ? 'text' : 'password'}
                value={passphrase}
                autoFocus
                placeholder="Client-side encryption passphrase"
                onChange={(e) => setPassphrase(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') void runUnlock()
                  if (e.key === 'Escape') void cancel()
                }}
              />
              <button
                type="button"
                className="toggle-visibility"
                onClick={() => setShowPass((s) => !s)}
                tabIndex={-1}
                aria-label={showPass ? 'Hide passphrase' : 'Show passphrase'}
              >
                {showPass ? (
                  <EyeOff width={15} height={15} />
                ) : (
                  <Eye width={15} height={15} />
                )}
              </button>
            </div>
          </label>

          <p className="muted small">
            The passphrase is used only in this browser to derive the key; it is
            never sent to the assistant.
          </p>

          {error && (
            <p className="error small">
              {error}
              {needsSignIn && (
                <button type="button" className="ghost" onClick={signInAgain}>
                  Sign in again
                </button>
              )}
            </p>
          )}
        </div>

        <div className="modal-foot">
          <button onClick={() => void cancel()} disabled={busy}>
            Cancel
          </button>
          <button
            className="primary"
            onClick={() => void runUnlock()}
            disabled={busy || !passphrase}
          >
            {busy ? phase || 'Working…' : 'Unlock'}
          </button>
        </div>
      </div>
    </div>
  )
}

/**
 * Read-only natural-language assistant, spoken over the AG-UI protocol.
 *
 * The thread is driven by an `@ag-ui/client` `HttpAgent` pointed at
 * `POST /api/agui/chat` (via `useAgUiRuntime`). The agent is created once and
 * reads the *current* access token from a ref on every run, so a silent token
 * renew does not reset the conversation. Unlock prompts arrive as AG-UI
 * interrupts and surface in `PassphraseInterruptModal`.
 */
export function ChatPanel({ token, onUnauthorized }: Props) {
  const tokenRef = useRef(token)
  const unauthorizedRef = useRef(onUnauthorized)
  const signInAgain = useSignInAgain()
  const [reauthError, setReauthError] = useState<string | null>(null)

  useEffect(() => {
    tokenRef.current = token
  }, [token])

  useEffect(() => {
    unauthorizedRef.current = onUnauthorized
  }, [onUnauthorized])

  const agent = useMemo(
    () =>
      new AuthedHttpAgent(
        '/api/agui/chat',
        () => tokenRef.current,
        // Route the stream 401 through the R25/R30 guard: redirect once, then
        // show the persistent-rejection hint with a "sign in again" action
        // instead of bouncing the tab through Keycloak on every run.
        (err) => {
          const message = guardUnauthorized(err, unauthorizedRef.current)
          if (message) setReauthError(message)
        },
      ),
    [],
  )

  const runtime = useAgUiRuntime({
    agent,
    onError: (error) => console.error('[agui] run failed', error),
  })

  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <div className="card chat-panel">
        <div className="card-head">
          <div className="meta">
            <MessageCircle width={17} height={17} style={{ color: 'var(--accent)' }} />
            <h3>Ask</h3>
          </div>
          <span className="pill">Read-only</span>
        </div>
        {reauthError && (
          <div className="banner error">
            <span className="dot" />
            <span className="text">{reauthError}</span>
            <span className="meta">
              <button type="button" className="ghost" onClick={signInAgain}>
                Sign in again
              </button>
            </span>
          </div>
        )}
        <ThreadPrimitive.Root className="chat-root">
          <ThreadPrimitive.Viewport className="chat-viewport">
            <AuiIf condition={(s) => s.thread.isEmpty}>
              <p className="chat-empty">
                Ask about your connections, credentials, or unlock state.
              </p>
            </AuiIf>
            <ThreadPrimitive.Messages>
              {({ message }) =>
                message.role === 'user' ? <UserMessage /> : <AssistantMessage />
              }
            </ThreadPrimitive.Messages>
          </ThreadPrimitive.Viewport>
          <ComposerPrimitive.Root className="chat-composer">
            <ComposerPrimitive.Input
              className="chat-input"
              placeholder="Ask about your connections, credentials, or unlock state…"
              rows={1}
              autoFocus
            />
            <ComposerPrimitive.Send className="primary chat-send">Send</ComposerPrimitive.Send>
          </ComposerPrimitive.Root>
        </ThreadPrimitive.Root>
      </div>
      <PassphraseInterruptModal token={token} onUnauthorized={onUnauthorized} />
    </AssistantRuntimeProvider>
  )
}
