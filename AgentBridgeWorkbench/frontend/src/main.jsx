import React from 'react'
import ReactDOM from 'react-dom/client'
import App from './App.jsx'
import { initializeTheme } from './ThemeToggle.jsx'

initializeTheme()

ReactDOM.createRoot(document.getElementById('root')).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>,
)
