import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import '@fontsource-variable/hanken-grotesk'
import '@fontsource/ibm-plex-mono/400.css'
import '@fontsource/ibm-plex-mono/500.css'
import '@fontsource/ibm-plex-mono/600.css'
import '@fontsource-variable/noto-sans-sc'
import './styles/tokens.css'
import './index.css'

async function start() {
  const [{ default: App }, { initializeBrowserLogin }] = await Promise.all([
    import('./App.tsx'),
    import('./stores/sessionStore'),
  ])
  try {
    await initializeBrowserLogin()
  } catch {
    startupError(true)
    return
  }
  createRoot(document.getElementById('root')!).render(
    <StrictMode>
      <App />
    </StrictMode>,
  )
}

function startupError(storage: boolean) {
  const message = document.getElementById('root')!
  message.setAttribute('role', 'alert')
  message.textContent = storage
    ? 'Octopus could not open browser storage for sign-in. Enable site storage and reload. '
    : 'Could not load Octopus. Check your connection and reload for the latest version. '
  const reload = document.createElement('button')
  reload.textContent = 'Reload Octopus'
  reload.className = 'underline'
  reload.onclick = () => window.location.reload()
  message.append(reload)
}

// The store also reads localStorage when its module is first evaluated.
void start().catch(error => startupError(error instanceof DOMException && error.name === 'SecurityError'))
