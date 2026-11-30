import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  server: {
    host: '0.0.0.0',
    port: 5173,
    proxy: {
      // Cloud endpoints live on the VPS orchestrator, not the local backend.
      // Order matters: the more specific prefix must come first.
      '/api/cloud': {
        target: process.env.VITE_ORCHESTRATOR_URL || 'http://localhost:8000',
        changeOrigin: true,
      },
      '/api': {
        target: 'http://backend:8000',
        changeOrigin: true,
      },
    },
    watch: {
      usePolling: true,
    },
  },
})
