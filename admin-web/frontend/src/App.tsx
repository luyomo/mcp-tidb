import { useAuth } from 'react-oidc-context'
import { ConnectionsPage } from './pages/ConnectionsPage'

function App() {
  const auth = useAuth()

  if (auth.isLoading) {
    return <div className="centered">Signing in…</div>
  }

  if (auth.error) {
    return (
      <div className="centered">
        <h2>Authentication error</h2>
        <p className="muted">{auth.error.message}</p>
        <button className="primary" onClick={() => void auth.signinRedirect()}>
          Retry login
        </button>
      </div>
    )
  }

  if (!auth.isAuthenticated) {
    return (
      <div className="centered">
        <h1>MCP Admin</h1>
        <p className="muted">Sign in to manage your database connections.</p>
        <button className="primary" onClick={() => void auth.signinRedirect()}>
          Sign in with TiDBKit
        </button>
      </div>
    )
  }

  return <ConnectionsPage />
}

export default App
