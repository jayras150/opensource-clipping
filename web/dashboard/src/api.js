const API_BASE = '/api'

export async function fetchJobs() {
  const res = await fetch(`${API_BASE}/jobs`)
  if (!res.ok) throw new Error('Failed to fetch jobs')
  return res.json()
}

export async function fetchJob(jobId) {
  const res = await fetch(`${API_BASE}/jobs/${jobId}`)
  if (!res.ok) throw new Error('Job not found')
  return res.json()
}

export async function createJob(payload) {
  const res = await fetch(`${API_BASE}/jobs`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
  if (!res.ok) {
    const err = await res.json().catch(() => ({}))
    throw new Error(err.detail || 'Failed to create job')
  }
  return res.json()
}

export async function deleteJob(jobId) {
  const res = await fetch(`${API_BASE}/jobs/${jobId}`, { method: 'DELETE' })
  if (!res.ok) throw new Error('Failed to delete job')
  return res.json()
}

export async function uploadVideo(file, onProgress) {
  const formData = new FormData()
  formData.append('file', file)

  const res = await fetch(`${API_BASE}/upload`, {
    method: 'POST',
    body: formData,
  })
  if (!res.ok) {
    const err = await res.json().catch(() => ({}))
    throw new Error(err.detail || 'Upload failed')
  }
  return res.json()
}

export async function fetchSettings() {
  const res = await fetch(`${API_BASE}/settings`)
  if (!res.ok) throw new Error('Failed to fetch settings')
  return res.json()
}

export async function updateSettings(payload) {
  const res = await fetch(`${API_BASE}/settings`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
  if (!res.ok) throw new Error('Failed to update settings')
  return res.json()
}

export async function fetchHealth() {
  const res = await fetch(`${API_BASE}/health`)
  if (!res.ok) throw new Error('Health check failed')
  return res.json()
}

export async function changeYoutubeCookies(file) {
  const options = file ? {
    method: 'PUT', headers: { 'Content-Type': 'application/octet-stream' }, body: file,
  } : { method: 'DELETE' }
  const res = await fetch(`${API_BASE}/settings/youtube-cookies`, { ...options, redirect: 'error' })
  if (!res.ok) {
    const error = new Error('YouTube cookies request failed')
    error.status = res.status
    throw error
  }
  return res.json()
}

// --- Cloud jobs (VPS orchestrator, see orchestrator/server.py) ---
// Default relative path keeps the Vite proxy / same-origin nginx rewrite working.
const CLOUD_API_BASE = import.meta.env.VITE_CLOUD_API_BASE || '/api/cloud'

export async function createCloudJob({ url, config = {} }) {
  const res = await fetch(`${CLOUD_API_BASE}/jobs`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ url, config }),
  })
  if (!res.ok) {
    const err = await res.json().catch(() => ({}))
    throw new Error(err.detail || 'Failed to create cloud job')
  }
  return res.json()
}

export async function fetchCloudJob(jobId) {
  const res = await fetch(`${CLOUD_API_BASE}/jobs/${jobId}`)
  if (!res.ok) {
    const err = await res.json().catch(() => ({}))
    throw new Error(err.detail || 'Cloud job not found')
  }
  return res.json()
}

export async function deleteCloudJob(jobId) {
  const res = await fetch(`${CLOUD_API_BASE}/jobs/${jobId}`, { method: 'DELETE' })
  if (!res.ok) {
    const err = await res.json().catch(() => ({}))
    throw new Error(err.detail || 'Failed to cancel cloud job')
  }
  return res.json()
}

export async function retryCloudJob(jobId) {
  const res = await fetch(`${CLOUD_API_BASE}/jobs/${jobId}/retry`, { method: 'POST' })
  if (!res.ok) {
    const err = await res.json().catch(() => ({}))
    throw new Error(err.detail || 'Failed to retry cloud job')
  }
  return res.json()
}

export async function downloadCloudJob(jobId) {
  const res = await fetch(`${CLOUD_API_BASE}/jobs/${jobId}/download`)
  if (!res.ok) {
    const err = await res.json().catch(() => ({}))
    throw new Error(err.detail || 'Download not ready')
  }
  return res.json()
}

export async function fetchCloudHealth() {
  const res = await fetch(`${CLOUD_API_BASE}/health`)
  if (!res.ok) throw new Error('Cloud health check failed')
  return res.json()
}

export const CLOUD_TERMINAL_STATES = ['completed', 'failed', 'cancelled']

export function createSSEConnection(jobId, onMessage) {
  const eventSource = new EventSource(`${API_BASE}/jobs/${jobId}/status`)

  eventSource.onmessage = (event) => {
    try {
      const data = JSON.parse(event.data)
      onMessage(data)
    } catch (e) {
      console.error('SSE parse error:', e)
    }
  }

  eventSource.onerror = () => {
    eventSource.close()
  }

  return eventSource
}
