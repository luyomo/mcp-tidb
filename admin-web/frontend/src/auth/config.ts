import { WebStorageStateStore } from 'oidc-client-ts'
import type { AuthProviderProps } from 'react-oidc-context'

const origin = window.location.origin

/**
 * Extra scope that makes the access token usable by the yomo MCP server
 * (its audience mapper attaches `aud=https://mcp.tidbkit.com`). Requested at
 * login so the same token can also unlock credentials via `/api/unlock`.
 */
const MCP_SCOPE = import.meta.env.VITE_OIDC_MCP_SCOPE ?? 'tidb-mcp:read'

/** sessionStorage key holding the URL to return to after the login redirect. */
const RETURN_TO_KEY = 'mcp-admin:return-to'

/**
 * Remember the current URL so a deep link survives the redirect to Keycloak and
 * back. The MCP server hands out unlock approval links of the form
 * `/?unlock=1&user_ids=...`; without this the query would be dropped after login.
 */
export function rememberReturnTo(): void {
  const { pathname, search, hash } = window.location
  if (search || hash) {
    window.sessionStorage.setItem(RETURN_TO_KEY, `${pathname}${search}${hash}`)
  }
}

/** Read and clear the URL saved by {@link rememberReturnTo}, if any. */
function consumeReturnTo(): string | null {
  const saved = window.sessionStorage.getItem(RETURN_TO_KEY)
  if (saved !== null) {
    window.sessionStorage.removeItem(RETURN_TO_KEY)
  }
  return saved
}

/**
 * OIDC / OAuth2 (Authorization Code + PKCE) configuration for the Keycloak
 * realm `mcp` at auth.tidbkit.com. Overridable through Vite env vars so the
 * same build works in dev and on mcp-admin.tidbkit.com.
 */
export const oidcConfig: AuthProviderProps = {
  authority:
    import.meta.env.VITE_OIDC_AUTHORITY ?? 'https://auth.tidbkit.com/realms/mcp',
  client_id: import.meta.env.VITE_OIDC_CLIENT_ID ?? 'mcp-admin-web',
  redirect_uri: import.meta.env.VITE_OIDC_REDIRECT_URI ?? `${origin}/`,
  post_logout_redirect_uri:
    import.meta.env.VITE_OIDC_POST_LOGOUT_REDIRECT_URI ?? `${origin}/`,
  response_type: 'code',
  scope: `openid profile email ${MCP_SCOPE}`,
  automaticSilentRenew: true,
  userStore: new WebStorageStateStore({ store: window.localStorage }),
  onSigninCallback: () => {
    // Drop the ?code=...&state=... left by the redirect, but restore any deep
    // link captured before login so approval links still open the right view.
    window.history.replaceState(
      {},
      document.title,
      consumeReturnTo() ?? window.location.pathname,
    )
  },
}
