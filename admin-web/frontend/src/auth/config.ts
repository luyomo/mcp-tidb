import { WebStorageStateStore } from 'oidc-client-ts'
import type { AuthProviderProps } from 'react-oidc-context'

const origin = window.location.origin

/**
 * Extra scope that makes the access token usable by the yomo MCP server
 * (its audience mapper attaches `aud=https://mcp.tidbkit.com`). Requested at
 * login so the same token can also unlock credentials via `/api/unlock`.
 */
const MCP_SCOPE = import.meta.env.VITE_OIDC_MCP_SCOPE ?? 'tidb-mcp:read'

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
    // Remove the ?code=...&state=... left in the URL after the redirect.
    window.history.replaceState({}, document.title, window.location.pathname)
  },
}
