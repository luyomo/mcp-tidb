import { useCallback, useEffect, useState } from 'react'
import { useAuth } from 'react-oidc-context'
import { ConnectionsPage } from './pages/ConnectionsPage'
import { PrivateEndpointsPage } from './pages/PrivateEndpointsPage'
import { UnlockApprovalPage } from './pages/UnlockApprovalPage'
import { rememberReturnTo } from './auth/config'

/** Whether the URL is an approval deep link placed by the MCP server's unlock tool. */
function isUnlockRequest(): boolean {
  return new URLSearchParams(window.location.search).get('unlock') === '1'
}

type Page = 'connections' | 'private-endpoints'

function App() {
  const auth = useAuth()
  const [unlockMode, setUnlockMode] = useState(isUnlockRequest)
  const [page, setPage] = useState<Page>('connections')

  // The approval params arrive either directly (already signed in) or via
  // `onSigninCallback` restoring them after the Keycloak redirect; re-check once
  // authentication settles so the deep link is honoured in both cases.
  useEffect(() => {
    if (auth.isAuthenticated) setUnlockMode(isUnlockRequest())
  }, [auth.isAuthenticated])

  const signIn = useCallback(() => {
    // Preserve the approval deep link across the redirect to Keycloak and back.
    rememberReturnTo()
    void auth.signinRedirect()
  }, [auth])

  const exitUnlock = useCallback(() => {
    window.history.replaceState({}, document.title, window.location.pathname)
    setUnlockMode(false)
  }, [])

  if (auth.isLoading) {
    return <div className="centered">Signing in…</div>
  }

  if (auth.error) {
    return (
      <div className="centered">
        <h2>Authentication error</h2>
        <p className="muted">{auth.error.message}</p>
        <button className="primary" onClick={signIn}>
          Retry login
        </button>
      </div>
    )
  }

  if (!auth.isAuthenticated) {
    return (
      <div className="centered">
        <h1>MCP Admin</h1>
        <p className="muted">
          {unlockMode
            ? 'Sign in to approve access to your locked database credentials.'
            : 'Sign in to manage your database connections.'}
        </p>
        <button className="primary" onClick={signIn}>
          Sign in with TiDBKit
        </button>
      </div>
    )
  }

  if (unlockMode) {
    return <UnlockApprovalPage onDone={exitUnlock} />
  }

  if (page === 'private-endpoints') {
    return <PrivateEndpointsPage onBack={() => setPage('connections')} />
  }

  return (
    <ConnectionsPage
      onNavigateToPrivateEndpoints={() => setPage('private-endpoints')}
    />
  )
}

export default App
