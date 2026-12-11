import { useCallback, useEffect, useRef } from 'react'
import type { DeepChat } from 'deep-chat'
import { api, ApiError } from '../api/client'
import { MessageCircle } from './icons'

interface Props {
  token: string
  onUnauthorized: () => void
}

/** The outgoing request body Deep Chat hands to `connect.handler`. */
interface DeepChatBody {
  messages?: { role: string; text: string }[]
}

/** The `signals` object Deep Chat passes to `connect.handler`. */
interface DeepChatSignals {
  onResponse: (response: { text?: string; error?: string }) => void
}

/**
 * Read-only natural-language assistant, backed by `POST /api/chat`.
 *
 * The `<deep-chat>` web component is imported lazily (it is ~500 kB) and
 * created imperatively so its `connect.handler` can read the *current* access
 * token on every message without being re-created when the token silently
 * renews.
 */
export function ChatPanel({ token, onUnauthorized }: Props) {
  const containerRef = useRef<HTMLDivElement | null>(null)
  const tokenRef = useRef(token)
  const unauthorizedRef = useRef(onUnauthorized)

  tokenRef.current = token
  unauthorizedRef.current = onUnauthorized

  const answer = useCallback(
    async (body: DeepChatBody, signals: DeepChatSignals) => {
      try {
        const { text } = await api.chat(tokenRef.current, body.messages ?? [])
        signals.onResponse({ text: text || 'No response.' })
      } catch (err) {
        if (err instanceof ApiError && err.status === 401) {
          unauthorizedRef.current()
          signals.onResponse({
            error: 'Your session expired. Please sign in again.',
          })
          return
        }
        signals.onResponse({
          error: err instanceof Error ? err.message : String(err),
        })
      }
    },
    [],
  )

  useEffect(() => {
    const container = containerRef.current
    if (!container) return
    let chat: DeepChat | undefined
    let cancelled = false
    void import('deep-chat').then(() => {
      if (cancelled) return
      chat = document.createElement('deep-chat')
      // Sizing is handled in index.css (`.chat-host deep-chat`): the component
      // needs a *concrete* height, since its `:host` is `display: table-cell`
      // and a percentage height would collapse to the content height, which
      // breaks the internal message scroller.
      chat.introMessage = {
        text: 'Ask about your connections, credentials, or unlock state.',
      }
      chat.connect = { handler: (body, signals) => void answer(body, signals) }
      container.appendChild(chat)
    })
    return () => {
      cancelled = true
      chat?.remove()
    }
  }, [answer])

  return (
    <div className="card chat-panel">
      <div className="card-head">
        <div className="meta">
          <MessageCircle width={17} height={17} style={{ color: 'var(--accent)' }} />
          <h3>Ask</h3>
        </div>
        <span className="pill">Read-only</span>
      </div>
      <div className="chat-host" ref={containerRef} />
    </div>
  )
}
