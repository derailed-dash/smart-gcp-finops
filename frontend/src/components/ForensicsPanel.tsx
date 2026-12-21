import { useState, useRef, useEffect } from 'react'
import { ArrowLeft, Copy, Check, ShieldAlert, Sparkles, Activity, Terminal } from 'lucide-react'

export interface HourlyPoint {
  hour: string
  cost: number | string | null
  delta?: number | string | null
}

export interface SkuMover {
  project?: string
  service?: string
  sku?: string
  deltaCost?: number | string | null
  volumeDeltaPct?: number | string | null
  unitRate?: string
}

export interface TelemetryEvidence {
  source?: string
  summary?: string
  status?: string
}

export interface GuardrailAction {
  label?: string
  command?: string
  prompt?: string
}

export interface ForensicsPayloadData {
  date?: string
  primaryDomain?: string
  currency?: string
  costBasis?: 'gross' | 'net' | string
  headlineDelta?: number | string | null
  headlineDeltaPct?: number | string | null
  peakHourUtc?: string
  peakHourCost?: number | string | null
  peakHourDelta?: number | string | null
  hourlyTimeline?: HourlyPoint[]
  skuMovers?: SkuMover[]
  telemetryEvidence?: TelemetryEvidence[]
  guardrailAction?: GuardrailAction
}

interface ForensicsPanelProps {
  data: ForensicsPayloadData
  currencySymbol: string
  isStreaming?: boolean
  onBackToDashboard: () => void
  onRunPrompt: (prompt: string) => void
}

const DOMAIN_LABELS: Record<string, string> = {
  gemini_ai: 'Gemini & AI',
  serverless: 'Serverless',
  bigquery: 'BigQuery',
  external_apis: 'Google / External APIs',
  persistent_infra: 'Persistent Infra',
}

function toFiniteNumber(value: unknown): number | null {
  if (value === null || value === undefined || value === '') return null
  const num = Number(value)
  return Number.isFinite(num) ? num : null
}

function normalizeHour(raw: string | undefined): string {
  return (raw || '').replace(/\s*UTC\s*$/i, '').trim()
}

function sanitiseCommand(cmd: string | undefined): string {
  if (!cmd) return ''
  let out = ''
  for (let i = 0; i < cmd.length; i += 1) {
    const code = cmd.charCodeAt(i)
    if (code === 10 || code === 13 || code === 9) {
      out += ' '
    } else if (code >= 32 && code !== 127) {
      out += cmd[i]
    }
  }
  return out.replace(/\s{2,}/g, ' ').trim()
}

export default function ForensicsPanel({
  data,
  currencySymbol,
  isStreaming = false,
  onBackToDashboard,
  onRunPrompt,
}: ForensicsPanelProps) {
  const [copiedCmd, setCopiedCmd] = useState(false)
  const copyTimerRef = useRef<number | null>(null)

  useEffect(() => {
    return () => {
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current)
      }
    }
  }, [])

  const hourly = Array.isArray(data.hourlyTimeline) ? data.hourlyTimeline : []
  const movers = Array.isArray(data.skuMovers) ? data.skuMovers : []
  const evidence = Array.isArray(data.telemetryEvidence) ? data.telemetryEvidence : []
  const domainKey = (data.primaryDomain || '').toLowerCase()
  const domainLabel = DOMAIN_LABELS[domainKey] || data.primaryDomain || 'Spend Forensics'
  const basisLabel = (data.costBasis || 'gross').toUpperCase()
  const maxHourCost =
    hourly.length > 0
      ? Math.max(...hourly.map((h) => toFiniteNumber(h.cost) ?? 0), 0.1)
      : 1

  const headlineDelta = toFiniteNumber(data.headlineDelta)
  const headlineDeltaPct = toFiniteNumber(data.headlineDeltaPct)
  const peakHourCost = toFiniteNumber(data.peakHourCost)
  const peakHourDelta = toFiniteNumber(data.peakHourDelta)
  const safeCommand = sanitiseCommand(data.guardrailAction?.command)

  const peakHourNorm = (() => {
    if (data.peakHourUtc) return normalizeHour(data.peakHourUtc)
    let best = ''
    let bestVal = -1
    for (const pt of hourly) {
      const val = toFiniteNumber(pt.cost) ?? 0
      if (val > bestVal) {
        bestVal = val
        best = normalizeHour(pt.hour)
      }
    }
    return best
  })()

  const peakDetails: string[] = []
  if (peakHourCost !== null) {
    peakDetails.push(`${currencySymbol}${peakHourCost.toFixed(2)}`)
  }
  if (peakHourDelta !== null) {
    peakDetails.push(`${peakHourDelta >= 0 ? '+' : ''}${currencySymbol}${peakHourDelta.toFixed(2)} HoH`)
  }

  const labelStep = hourly.length > 20 ? 3 : hourly.length > 14 ? 2 : 1

  const handleCopyCommand = async (cmd: string) => {
    if (!cmd) return
    try {
      let copied = false
      if (navigator.clipboard && navigator.clipboard.writeText) {
        try {
          await navigator.clipboard.writeText(cmd)
          copied = true
        } catch {
          // Fallback to hidden textarea below
        }
      }
      if (!copied) {
        const ta = document.createElement('textarea')
        ta.value = cmd
        ta.style.position = 'fixed'
        ta.style.opacity = '0'
        document.body.appendChild(ta)
        try {
          ta.focus()
          ta.select()
          copied = document.execCommand('copy')
        } finally {
          document.body.removeChild(ta)
        }
      }
      if (!copied) return
      setCopiedCmd(true)
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current)
      }
      copyTimerRef.current = window.setTimeout(() => {
        setCopiedCmd(false)
        copyTimerRef.current = null
      }, 2000)
    } catch (err) {
      console.error('Failed to copy guardrail command:', err)
    }
  }

  return (
    <div className="forensics-panel">
      <div className="forensics-header">
        <div>
          <div className="forensics-badges">
            <span className="forensics-domain-badge">{domainLabel}</span>
            <span className="forensics-basis-badge">{basisLabel}</span>
            {data.date && <span className="forensics-date-badge">{data.date}</span>}
          </div>
          <h2 className="forensics-title">
            Spend Spike Forensics
            {headlineDelta !== null && (
              <span className={headlineDelta >= 0 ? 'text-glow-red' : 'text-glow-emerald'}>
                {' '}
                {headlineDelta >= 0 ? '+' : ''}
                {currencySymbol}
                {headlineDelta.toLocaleString(undefined, {
                  minimumFractionDigits: 2,
                  maximumFractionDigits: 2,
                })}
                {headlineDeltaPct !== null
                  ? ` (${headlineDeltaPct >= 0 ? '+' : ''}${headlineDeltaPct.toFixed(0)}%)`
                  : ''}
              </span>
            )}
          </h2>
          {peakHourNorm && (
            <div className="forensics-subtitle">
              Peak UTC hour: <strong>{peakHourNorm}</strong>
              {peakDetails.length > 0 ? ` (${peakDetails.join(', ')})` : ''}
            </div>
          )}
        </div>
        <button type="button" className="btn-action forensics-back-btn" onClick={onBackToDashboard}>
          <ArrowLeft size={13} />
          Back to Dashboard
        </button>
      </div>

      {hourly.length > 0 && (
        <div className="chart-card forensics-section">
          <div className="chart-header">
            <div className="chart-title" style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
              <Activity size={14} style={{ color: 'var(--color-primary)' }} />
              Hourly Spike Timeline (UTC)
            </div>
            <span style={{ fontFamily: 'var(--font-mono)', fontSize: '11px', color: 'var(--color-text-muted)' }}>
              Peak highlighted in coral
            </span>
          </div>
          <div style={{ width: '100%', height: '180px' }}>
            <svg
              viewBox="0 0 640 160"
              width="100%"
              height="100%"
              role="img"
              aria-label="Hourly spend spike timeline in UTC"
              style={{ overflow: 'visible' }}
            >
              {[0, 0.5, 1].map((ratio) => {
                const y = 132 - ratio * 112
                return (
                  <g key={ratio}>
                    <line
                      x1="44"
                      y1={y}
                      x2="628"
                      y2={y}
                      stroke="rgba(255,255,255,0.06)"
                      strokeDasharray={ratio === 0 ? 'none' : '3 3'}
                    />
                    <text
                      x="38"
                      y={y + 3}
                      fill="var(--color-text-muted)"
                      fontFamily="var(--font-mono)"
                      fontSize="9"
                      textAnchor="end"
                    >
                      {currencySymbol}
                      {(ratio * maxHourCost).toFixed(2)}
                    </text>
                  </g>
                )
              })}
              {hourly.map((pt, idx) => {
                const slot = 576 / Math.max(hourly.length, 1)
                const barWidth = Math.max(Math.min(slot * 0.62, 34), 8)
                const cx = 52 + slot * idx + slot / 2
                const costVal = Math.max(toFiniteNumber(pt.cost) ?? 0, 0)
                const deltaVal = toFiniteNumber(pt.delta)
                const barHeight = (costVal / maxHourCost) * 112
                const normPtHour = normalizeHour(pt.hour)
                const isPeak = Boolean(peakHourNorm && normPtHour === peakHourNorm)
                const showLabel =
                  isPeak || idx === 0 || idx === hourly.length - 1 || idx % labelStep === 0
                return (
                  <g key={`${pt.hour}-${idx}`}>
                    <rect
                      x={cx - barWidth / 2}
                      y={132 - barHeight}
                      width={barWidth}
                      height={Math.max(barHeight, 2)}
                      rx="3"
                      fill={isPeak ? 'var(--color-error)' : 'var(--color-tertiary)'}
                      opacity={isPeak ? 0.92 : 0.6}
                      style={isPeak ? { filter: 'drop-shadow(0 0 8px rgba(239, 68, 68, 0.45))' } : undefined}
                    >
                      <title>
                        {`${normPtHour || pt.hour} UTC: ${currencySymbol}${costVal.toFixed(2)}${deltaVal !== null ? ` (${deltaVal >= 0 ? '+' : ''}${currencySymbol}${deltaVal.toFixed(2)} HoH)` : ''}`}
                      </title>
                    </rect>
                    {showLabel && (
                      <text
                        x={cx}
                        y="150"
                        fill={isPeak ? 'var(--color-error)' : 'var(--color-text-muted)'}
                        fontFamily="var(--font-mono)"
                        fontSize="9"
                        textAnchor="middle"
                        fontWeight={isPeak ? '700' : '400'}
                      >
                        {normPtHour || pt.hour}
                      </text>
                    )}
                  </g>
                )
              })}
            </svg>
          </div>
        </div>
      )}

      {movers.length > 0 && (
        <div className="table-card forensics-section">
          <div className="table-title" style={{ marginBottom: '12px' }}>Top SKU & Unit Delta Movers</div>
          <div style={{ overflowX: 'auto' }}>
            <table className="cyber-table">
              <thead>
                <tr>
                  <th>Project</th>
                  <th>Service / SKU</th>
                  <th style={{ textAlign: 'right' }}>Delta Cost</th>
                  <th style={{ textAlign: 'right' }}>Volume Delta</th>
                  <th style={{ textAlign: 'right' }}>Unit Rate</th>
                </tr>
              </thead>
              <tbody>
                {movers.map((m, idx) => {
                  const deltaCost = toFiniteNumber(m.deltaCost)
                  const volPct = toFiniteNumber(m.volumeDeltaPct)
                  return (
                    <tr key={idx}>
                      <td style={{ fontFamily: 'var(--font-mono)', color: '#FFFFFF' }}>{m.project || '—'}</td>
                      <td>
                        <div style={{ fontWeight: 600, color: '#FFFFFF' }}>{m.service || '—'}</div>
                        {m.sku && <div style={{ fontSize: '11px', color: 'var(--color-text-secondary)' }}>{m.sku}</div>}
                      </td>
                      <td
                        style={{ fontFamily: 'var(--font-mono)', textAlign: 'right', fontWeight: 600 }}
                        className={(deltaCost ?? 0) >= 0 ? 'text-glow-red' : 'text-glow-emerald'}
                      >
                        {deltaCost !== null
                          ? `${deltaCost >= 0 ? '+' : ''}${currencySymbol}${deltaCost.toFixed(2)}`
                          : '—'}
                      </td>
                      <td style={{ fontFamily: 'var(--font-mono)', textAlign: 'right', color: 'var(--color-text-secondary)' }}>
                        {volPct !== null
                          ? `${volPct >= 0 ? '+' : ''}${volPct.toFixed(1)}%`
                          : '—'}
                      </td>
                      <td style={{ fontFamily: 'var(--font-mono)', textAlign: 'right', color: 'var(--color-tertiary)' }}>
                        {m.unitRate || '—'}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {evidence.length > 0 && (
        <div className="forensics-evidence-grid forensics-section">
          {evidence.map((ev, idx) => {
            const status = (ev.status || 'info').toLowerCase()
            return (
              <div key={idx} className={`forensics-evidence-card status-${status}`}>
                <div className="forensics-evidence-header">
                  <Terminal size={12} style={{ color: 'var(--color-primary)' }} />
                  <span>{ev.source || 'Telemetry'}</span>
                </div>
                <p className="forensics-evidence-text">{ev.summary || ''}</p>
              </div>
            )
          })}
        </div>
      )}

      <div className="table-card forensics-section forensics-actions">
        <div className="forensics-actions-header">
          <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
            <ShieldAlert size={15} style={{ color: 'var(--color-primary)' }} />
            <span className="table-title" style={{ fontSize: '14px' }}>
              {data.guardrailAction?.label || 'Next Forensic Actions & Guardrails'}
            </span>
          </div>
          <div className="forensics-action-buttons">
            <button
              type="button"
              className="btn-action"
              disabled={isStreaming}
              onClick={() =>
                onRunPrompt(
                  data.guardrailAction?.prompt ||
                    `Audit cost guardrails and spend caps for the projects involved in the ${data.date || 'recent'} spike.`
                )
              }
            >
              <ShieldAlert size={12} />
              Audit Guardrails
            </button>
            <button
              type="button"
              className="btn-action forensics-primary-btn"
              disabled={isStreaming}
              onClick={() =>
                onRunPrompt(
                  'Recommend concrete cost optimisations, rightsizing, and spend controls for the spikes identified above — check Cloud Recommender v1 first and include tailored Gemini, API, and serverless tuning.'
                )
              }
            >
              <Sparkles size={12} />
              Recommendations
            </button>
          </div>
        </div>
        {safeCommand && (
          <div className="forensics-command-box" title="Review command before running">
            <code>{safeCommand}</code>
            <button
              type="button"
              className="icon-action-btn"
              onClick={() => handleCopyCommand(safeCommand)}
              title={copiedCmd ? 'Copied command' : 'Copy CLI command (review before running)'}
              aria-label={copiedCmd ? 'Copied command' : 'Copy CLI command'}
            >
              {copiedCmd ? <Check size={13} /> : <Copy size={13} />}
            </button>
          </div>
        )}
      </div>
    </div>
  )
}
