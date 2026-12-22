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
  await initializeBrowserLogin()
  createRoot(document.getElementById('root')!).render(
    <StrictMode>
      <App />
    </StrictMode>,
  )
}

void start().catch(() => {
  const message = document.getElementById('root')!
  message.setAttribute('role', 'alert')
  message.textContent = 'Octopus could not open browser storage for sign-in. Enable site storage and reload.'
})
