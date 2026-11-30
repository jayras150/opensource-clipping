import { useState, useEffect, useCallback, useRef } from 'react'
import { useParams, Link } from 'react-router-dom'
import {
  fetchCloudJob, deleteCloudJob, retryCloudJob, downloadCloudJob,
  CLOUD_TERMINAL_STATES,
} from '../api'

const POLL_MS = 4000

const STATE_LABELS = {
  provisioning: 'Provisioning GPU',
  running: 'Running',
  completed: 'Completed',
  failed: 'Failed',
  cancelled: 'Cancelled',
}

function formatDate(dateStr) {
  if (!dateStr) return '—'
  return new Date(dateStr).toLocaleString('id-ID', {
    day: '2-digit', month: 'short', year: 'numeric',
    hour: '2-digit', minute: '2-digit',
  })
}

function CloudJobDetail() {
  const { jobId } = useParams()
  const [job, setJob] = useState(null)
  const [result, setResult] = useState(null)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const timerRef = useRef(null)

  const loadResult = useCallback(async () => {
    try {
      setResult(await downloadCloudJob(jobId))
    } catch (err) {
      setError(err.message)
    }
  }, [jobId])

  const poll = useCallback(async () => {
    try {
      const data = await fetchCloudJob(jobId)
      setJob(data)
      if (data.state === 'completed') await loadResult()
      // Keep polling until the state is terminal.
      if (!CLOUD_TERMINAL_STATES.includes(data.state)) {
        timerRef.current = setTimeout(poll, POLL_MS)
      }
    } catch (err) {
      setError(err.message)
    } finally {
      setLoading(false)
    }
  }, [jobId, loadResult])

  useEffect(() => {
    poll()
    return () => clearTimeout(timerRef.current)
  }, [poll])

  const handleCancel = async () => {
    if (!window.confirm('Batalkan job ini? Instance GPU akan dihapus.')) return
    setBusy(true)
    setError('')
    try {
      const data = await deleteCloudJob(jobId)
      setJob(prev => ({ ...prev, state: data.state, instance_id: null }))
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }

  const handleRetry = async () => {
    setBusy(true)
    setError('')
    setResult(null)
    try {
      await retryCloudJob(jobId)
      setJob(prev => ({ ...prev, state: 'provisioning', error: null, progress: 0 }))
      clearTimeout(timerRef.current)
      poll()
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }

  if (loading) return <div className="empty-state"><div className="spinner"></div></div>
  if (!job) return <div className="empty-state"><h3>Cloud job not found</h3></div>

  const terminal = CLOUD_TERMINAL_STATES.includes(job.state)
  const percent = job.progress || 0

  return (
    <div className="fade-in">
      <div className="page-header">
        <div>
          <h2>Cloud Job #{job.job_id}</h2>
          <p>{job.url || 'Cloud render'}</p>
        </div>
        <div style={{ display: 'flex', gap: '8px', flexWrap: 'wrap' }}>
          <span className={`badge badge-${job.state}`}>{STATE_LABELS[job.state] || job.state}</span>
          {!terminal && (
            <button className="btn btn-danger btn-sm" onClick={handleCancel} disabled={busy}>
              🛑 Cancel
            </button>
          )}
          {terminal && (
            <button className="btn btn-secondary btn-sm" onClick={handleRetry} disabled={busy}>
              🔁 Retry
            </button>
          )}
          <Link to="/cloud" className="btn btn-ghost btn-sm">← Back</Link>
        </div>
      </div>

      {error && (
        <div className="card" style={{ marginBottom: '16px', borderColor: 'rgba(239,68,68,0.2)' }}>
          <p style={{ fontSize: '13px', color: 'var(--error)' }}>⚠️ {error}</p>
        </div>
      )}

      {!terminal && (
        <div className="card" style={{ marginBottom: '16px' }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: '8px' }}>
            <span style={{ fontSize: '13px', fontWeight: 600 }}>{job.message || STATE_LABELS[job.state]}</span>
            <span style={{ fontSize: '13px', color: 'var(--accent-hover)' }}>{Math.round(percent)}%</span>
          </div>
          <div className="progress-bar-bg">
            <div className="progress-bar-fill" style={{ width: `${percent}%` }}></div>
          </div>
          <p style={{ fontSize: '12px', color: 'var(--text-tertiary)', marginTop: '10px' }}>
            Polling tiap {POLL_MS / 1000}s — berhenti otomatis saat status terminal.
          </p>
        </div>
      )}

      {job.error && (
        <div className="card" style={{ marginBottom: '16px', borderColor: 'rgba(239,68,68,0.2)' }}>
          <h3 style={{ color: 'var(--error)', fontSize: '14px', marginBottom: '8px' }}>❌ Error</h3>
          <p style={{ fontSize: '13px', color: 'var(--text-secondary)' }}>{job.error}</p>
        </div>
      )}

      {job.state === 'completed' && (
        <div className="card" style={{ marginBottom: '16px' }}>
          <h3 className="card-title" style={{ marginBottom: '12px' }}>📦 Hasil</h3>
          {result?.manifest_url && (
            <a href={result.manifest_url} download className="btn btn-secondary btn-sm" style={{ marginBottom: '12px', display: 'inline-flex' }}>
              ⬇️ Download Manifest
            </a>
          )}
          {!result && <p style={{ fontSize: '13px', color: 'var(--text-tertiary)' }}>Mengambil hasil dari storage...</p>}
          {result && result.clips?.length === 0 && (
            <p style={{ fontSize: '13px', color: 'var(--text-tertiary)' }}>Manifest belum berisi klip.</p>
          )}
        </div>
      )}

      {result?.clips?.length > 0 && (
        <>
          <h3 style={{ fontSize: '16px', fontWeight: 700, marginBottom: '16px' }}>
            🎞️ Generated Clips ({result.clips.length})
          </h3>
          <div className="clip-grid">
            {result.clips.map((clip, i) => (
              <div key={`${clip.filename}-${i}`} className="clip-card">
                {clip.url && <video className="clip-video" controls preload="metadata" src={clip.url} />}
                <div className="clip-body">
                  <div className="clip-title">{clip.filename || `Clip ${clip.rank}`}</div>
                  <div className="clip-stats">
                    <span>Rank #{clip.rank}</span>
                  </div>
                  <div className="clip-actions">
                    {clip.url && (
                      <a href={clip.url} download className="btn btn-secondary btn-sm">⬇️ Download</a>
                    )}
                  </div>
                </div>
              </div>
            ))}
          </div>
        </>
      )}

      <div className="card" style={{ marginTop: '20px' }}>
        <h3 style={{ fontSize: '14px', fontWeight: 700, marginBottom: '10px' }}>ℹ️ Detail</h3>
        <div style={{ display: 'grid', gap: '6px', fontSize: '13px', color: 'var(--text-secondary)' }}>
          <div>Dibuat: {formatDate(job.created_at)}</div>
          <div>Mulai: {formatDate(job.started_at)}</div>
          <div>Selesai: {formatDate(job.finished_at)}</div>
          <div>Heartbeat: {formatDate(job.last_seen)}</div>
          {job.instance_id && <div>Instance Vast.ai: {job.instance_id}</div>}
        </div>
      </div>
    </div>
  )
}

export default CloudJobDetail