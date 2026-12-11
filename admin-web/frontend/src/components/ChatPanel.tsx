import { useEffect, useMemo, useRef } from 'react'
import {
  AuiIf,
  AssistantRuntimeProvider,
  ComposerPrimitive,
  MessagePartPrimitive,
  MessagePrimitive,
  ThreadPrimitive,
  useLocalRuntime,
  type ChatModelAdapter,
  type ThreadMessage,
} from '@assistant-ui/react'
import { api, ApiError } from '../api/client'
import type { ChatMessage } from '../types'
import { MessageCircle } from './icons'

interface Props {
  token: string
  onUnauthorized: () => void
}

/** Join a message's text parts into the single string `/api/chat` expects. */
function toWireMessages(messages: readonly ThreadMessage[]): ChatMessage[] {
  return messages
    .filter((m) => m.role === 'user' || m.role === 'assistant')
    .map((m) => ({
      role: m.role,
      text: m.content.map((part) => (part.type === 'text' ? part.text : '')).join(''),
    }))
    .filter((m) => m.text.trim().length > 0)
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
        <p className="chat-error">Something went wrong. Please try again.</p>
      </MessagePrimitive.Error>
    </MessagePrimitive.Root>
  )
}

/**
 * Read-only natural-language assistant, backed by `POST /api/chat`.
 *
 * Uses the assistant-ui primitives driven by a `useLocalRuntime` adapter. The
 * adapter is created once and reads the *current* access token from a ref on
 * every message, so a silent token renew does not reset the conversation.
 */
export function ChatPanel({ token, onUnauthorized }: Props) {
  const tokenRef = useRef(token)
  const unauthorizedRef = useRef(onUnauthorized)

  useEffect(() => {
    tokenRef.current = token
  }, [token])

  useEffect(() => {
    unauthorizedRef.current = onUnauthorized
  }, [onUnauthorized])

  const adapter = useMemo<ChatModelAdapter>(
    () => ({
      async run({ messages }) {
        try {
          const { text } = await api.chat(tokenRef.current, toWireMessages(messages))
          return { content: [{ type: 'text', text: text || 'No response.' }] }
        } catch (err) {
          if (err instanceof ApiError && err.status === 401) {
            unauthorizedRef.current()
            throw new Error('Your session expired. Please sign in again.')
          }
          throw err instanceof Error ? err : new Error(String(err))
        }
      },
    }),
    [],
  )

  const runtime = useLocalRuntime(adapter)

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
    </AssistantRuntimeProvider>
  )
}
