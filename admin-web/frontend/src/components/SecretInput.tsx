import { useState } from 'react'
import type { FocusEvent, InputHTMLAttributes } from 'react'

/**
 * Password input that browser password managers leave alone.
 *
 * Browsers ignore ``autocomplete="off"`` for their own save/update prompts, so
 * the field starts ``readOnly`` (which suppresses the prompt) and is unlocked
 * on first focus. Third-party password managers are opted out via their ignore
 * flags as well. The value is still submitted and displayed normally.
 */
export function SecretInput({
  onFocus,
  autoComplete = 'off',
  ...props
}: InputHTMLAttributes<HTMLInputElement>) {
  const [locked, setLocked] = useState(true)
  return (
    <input
      {...props}
      readOnly={locked}
      autoComplete={autoComplete}
      data-lpignore="true"
      data-1p-ignore="true"
      data-bwignore="true"
      data-form-type="other"
      onFocus={(e: FocusEvent<HTMLInputElement>) => {
        setLocked(false)
        onFocus?.(e)
      }}
    />
  )
}
