import { useState, useEffect, useRef } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import {
  createCloudJob, fetchCloudJob, fetchCloudHealth, CLOUD_TERMINAL_STATES,
} from '../api'

const POLL_MS = 4000

const STATE_LABELS = {
  provisioning: 'Provisioning',
  running: 'Running',
  completed: 'Completed',
  failed: 'Failed',
  cancelled: 'Cancelled',
}

// The orchestrator has no list endpoint, so the browser remembers the ids it
// created and polls each one until it reaches a terminal state.
const IDS_KEY = 'osc.cloudJobIds'

function loadIds() {
  try {
    const raw = JSON.parse(localStorage.getItem(IDS_KEY) || '[]')
    return Array.isArray(raw) ? raw.filter(id => typeof id === 'string') : []
  } catch {
    return []
  }
}

function saveIds(ids) {
  localStorage.setItem(IDS_KEY, JSON.stringify(ids))
}

function hostOf(url) {
  try {
    return new URL(url).hostname.replace('www.', '')
  } catch {
    return 'Cloud job'
  }
}

function formatDate(dateStr) {
  if (!dateStr) return '—'
  return new Date(dateStr).toLocaleString('id-ID', {
    day: '2-digit', month: 'short', year: 'numeric',
    hour: '2-digit', minute: '2-digit',
  })
}

function CloudJobs() {
  const navigate = useNavigate()
  const [url, setUrl] = useState('')
  const [clips, setClips] = useState(7)
  const [ratio, setRatio] = useState('9:16')
  const [fontStyle, setFontStyle] = useState('HORMOZI')
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')

  const [jobs, setJobs] = useState([])
  const [loading, setLoading] = useState(true)
  const [health, setHealth] = useState(null)
  const idsRef = useRef([])

  useEffect(() => {
    idsRef.current = loadIds()
    fetchCloudHealth().then(setHealth).catch(() => setHealth(null))
    refresh()
  }, [])

  const refresh = async () => {
    const ids = idsRef.current
    const results = await Promise.all(ids.map(async id => {
      try {
        return await fetchCloudJob(id)
      } catch {
        return null
      }
    }))
    setJobs(results.filter(Boolean))
    setLoading(false)
  }

  // Poll only while at least one tracked job is non-terminal.
  const activeCount = jobs.filter(job => !CLOUD_TERMINAL_STATES.includes(job.state)).length
  useEffect(() => {
    if (idsRef.current.length === 0) return
    if (jobs.length > 0 && activeCount === 0) return
    const interval = setInterval(refresh, POLL_MS)
    return () => clearInterval(interval)
  }, [activeCount, jobs.length])

  const handleSubmit = async (e) => {
    e.preventDefault()
    setError('')
    if (!url.trim()) {
      setError('URL video tidak boleh kosong')
      return
    }
    setSubmitting(true)
    try {
      const job = await createCloudJob({
        url: url.trim(),
        config: { clips, ratio, font_style: fontStyle },
      })
      idsRef.current = [job.job_id, ...idsRef.current]
      saveIds(idsRef.current)
      setUrl('')
      navigate(`/cloud/${job.job_id}`)
    } catch (err) {
      setError(err.message)
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="fade-in">
      <div className="page-header">
        <div>
          <h2>Cloud Jobs</h2>
          <p>Render di GPU Vast.ai — hasil diunggah ke S3/R2</p>
        </div>
        <span className={`badge ${health?.ok ? 'badge-completed' : 'badge-failed'}`}>
          {health?.ok ? 'Orchestrator Online' : 'Orchestrator Offline'}
        </span>
      </div>

      <form onSubmit={handleSubmit}>
        <div className="card" style={{ marginBottom: '16px' }}>
          <h3 className="card-title" style={{ marginBottom: '16px' }}>🚀 Job Cloud Baru</h3>
          <div className="form-group">
            <label className="form-label">Video URL</label>
            <input
              className="form-input"
              type="url"
              placeholder="https://www.youtube.com/watch?v=..."
              value={url}
              onChange={(e) => setUrl(e.target.value)}
            />
            <p className="form-hint">YouTube, TikTok, Instagram, Google Drive</p>
          </div>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(160px, 1fr))', gap: '12px' }}>
            <div className="form-group">
              <label className="form-label">Number of Clips</label>
              <input className="form-input" type="number" min="1" max="30" value={clips}
                onChange={(e) => setClips(parseInt(e.target.value) || 7)} />
            </div>
            <div className="form-group">
              <label className="form-label">Aspect Ratio</label>
              <select className="form-select" value={ratio} onChange={(e) => setRatio(e.target.value)}>
                <option value="9:16">9:16 (Vertical)</option>
                <option value="16:9">16:9 (Horizontal)</option>
                <option value="1:1">1:1 (Square)</option>
              </select>
            </div>
            <div className="form-group">
              <label className="form-label">Font Style</label>
              <select className="form-select" value={fontStyle} onChange={(e) => setFontStyle(e.target.value)}>
                <option value="HORMOZI">Hormozi</option>
                <option value="DEFAULT">Default</option>
                <option value="STORYTELLER">Storyteller</option>
                <option value="CINEMATIC">Cinematic</option>
              </select>
            </div>
          </div>
          <button type="submit" className="btn btn-primary" disabled={submitting}>
            {submitting ? <><span className="spinner"></span> Membuat...</> : '☁️ Launch Cloud Job'}
          </button>
        </div>
      </form>

      {error && (
        <div style={{ background: 'var(--error-dim)', border: '1px solid rgba(239,68,68,0.2)', borderRadius: 'var(--radius-md)', padding: '12px 16px', marginBottom: '16px', color: 'var(--error)', fontSize: '13px' }}>
          ⚠️ {error}
        </div>
      )}

      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', margin: '24px 0 14px' }}>
        <h3 style={{ fontSize: '16px', fontWeight: 700 }}>🖥️ Job Cloud</h3>
        <span style={{ fontSize: '12px', color: 'var(--text-tertiary)' }}>
          {jobs.length} job · {activeCount} aktif
        </span>
      </div>

      {loading ? (
        <div className="empty-state"><div className="spinner"></div></div>
      ) : jobs.length === 0 ? (
        <div className="empty-state">
          <div className="icon">☁️</div>
          <h3>Belum ada job cloud</h3>
          <p>Masukkan URL di atas untuk menjalankan render di GPU cloud.</p>
        </div>
      ) : (
        <div className="job-grid">
          {jobs.map(job => (
            <Link to={`/cloud/${job.job_id}`} key={job.job_id} className="job-card">
              <div className="job-info">
                <h3>
                  {job.url ? hostOf(job.url) : 'Cloud job'}
                  <span style={{ color: 'var(--text-muted)', fontWeight: 400, marginLeft: '8px', fontSize: '12px' }}>#{job.job_id}</span>
                </h3>
                <div className="job-meta">
                  <span>{formatDate(job.created_at)}</span>
                  {job.message && !CLOUD_TERMINAL_STATES.includes(job.state) && (
                    <span style={{ color: 'var(--accent-hover)' }}>{job.message}</span>
                  )}
                  {job.error && <span style={{ color: 'var(--error)' }}>⚠ {job.error}</span>}
                </div>
              </div>
              <div>
                <span className={`badge badge-${job.state}`}>
                  {STATE_LABELS[job.state] || job.state}
                </span>
              </div>
            </Link>
          ))}
        </div>
      )}
    </div>
  )
}

export default CloudJobs