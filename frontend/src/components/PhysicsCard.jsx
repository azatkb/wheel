import { useState } from 'react'
import { fSI } from '../hooks/useChart'
import LajtnerStats from './LajtnerStats'

// SI prefix formatters
const fmtOmega = (v) => {
  if (!v) return '0 rad/s'
  const dps = (v * 180 / Math.PI)
  if (dps >= 1) return dps.toFixed(2) + ' °/s'
  return v.toFixed(4) + ' rad/s'
}
const fmtPower = (v) => {
  if (v == null || v === 0) return '0 W'
  const a = Math.abs(v)
  if (a >= 1)     return v.toFixed(4) + ' W'
  if (a >= 1e-3)  return (v*1e3).toFixed(4) + ' mW'
  if (a >= 1e-6)  return (v*1e6).toFixed(4) + ' µW'
  if (a >= 1e-9)  return (v*1e9).toFixed(4) + ' nW'
  if (a >= 1e-12) return (v*1e12).toFixed(4) + ' pW'
  const e = Math.floor(Math.log10(a))
  return (v/Math.pow(10,e)).toFixed(3) + 'e' + e + ' W'
}

// SI prefix formatter for Force
const fmtForce = (v) => {
  if (v == null || v === 0) return '0 N'
  const a = Math.abs(v)
  if (a >= 1)        return v.toFixed(4) + ' N'
  if (a >= 1e-3)     return (v * 1e3).toFixed(4) + ' mN'
  if (a >= 1e-6)     return (v * 1e6).toFixed(4) + ' µN'
  if (a >= 1e-9)     return (v * 1e9).toFixed(4) + ' nN'
  if (a >= 1e-12)    return (v * 1e12).toFixed(4) + ' pN'
  const exp = Math.floor(Math.log10(a))
  return (v / Math.pow(10, exp)).toFixed(3) + 'e' + exp + ' N'
}

const _SI = [[1e12,'T'],[1e9,'G'],[1e6,'M'],[1e3,'k'],[1,''],[1e-3,'m'],[1e-6,'µ'],[1e-9,'n'],[1e-12,'p'],[1e-15,'f']]
const fmtSI = (v, u='') => {
  if (!v && v !== 0) return '—'
  const a = Math.abs(v)
  for (const [f,p] of _SI) if (a >= f*0.999) return (v/f).toFixed(3)+' '+p+u
  return v.toExponential(2)+' '+u
}

// Lajtner Resonance formatter: 3.56e+14 → 3.56L+14R
const fmtLR = (v) => {
  if (!v) return '0 LR'
  const s = (+v).toExponential(2)  // e.g. "3.56e+24"
  const [mantissa, exp] = s.split('e')
  const expNum = exp.replace('-0','-').replace('+0','+')
  const signed = expNum.startsWith('-') ? expNum : (expNum.startsWith('+') ? expNum : '+' + expNum)
  return `${mantissa}L ${signed}R`
}

// Extract k (the R exponent) from a Lajtner Resonance value.
const lrExponent = (v) => {
  if (!v || v <= 0) return null
  return Math.round(Math.log10(Math.abs(+v)))
}

// Brain-photon impossibility calculation (per the agreed physics).
//   a = 10^11 neurons, f_source = 800 Hz (literature max neuron frequency)
//   f_combined = a * f_source = 8e13 Hz   (simultaneous emission, 1 photon each)
//   t = freq / (a * f_source)   seconds to accumulate freq Hz-equivalent
const A_SOURCES = 1e11
const F_SOURCE  = 800
const H_EV      = 4.135667696e-15
const F_COMBINED = A_SOURCES * F_SOURCE            // 8e13 Hz
const E_COMBINED_EV = F_COMBINED * H_EV            // ≈ 0.827 eV

const brainPhotonTime = (freq) => freq / (A_SOURCES * F_SOURCE)

const fmtDuration = (t) => {
  if (!isFinite(t)) return '—'
  if (t < 60)     return `${t.toFixed(1)} seconds`
  if (t < 3600)   { const m = Math.floor(t/60); const s = Math.round(t%60); return `${m} min ${s} s` }
  if (t < 86400)  { const h = Math.floor(t/3600); const m = Math.round((t%3600)/60); return `${h} h ${m} min` }
  const days = t / 86400
  if (days < 365) return `${days.toFixed(1)} days`
  const years = days / 365
  if (years < 1e6) return `${years.toLocaleString(undefined,{maximumFractionDigits:0})} years`
  return `${years.toExponential(2)} years`
}

// SVG Star component
const Star = ({ filled, color = '#FFD700', size = 22 }) => (
  <svg width={size} height={size} viewBox="0 0 24 24" style={{display:'inline-block'}}>
    <polygon
      points="12,2 15.09,8.26 22,9.27 17,14.14 18.18,21.02 12,17.77 5.82,21.02 7,14.14 2,9.27 8.91,8.26"
      fill={filled ? color : 'none'}
      stroke={color}
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
    />
  </svg>
)

// Yellow stars = own personal best comparison
// Red stars = comparison vs group
// Star mapping (same for yellow & red):
//   0 stars = zero / no result
//   3 stars = about the average
//   5 stars = above the average
const starsFromPct = (pct) => {
  if (pct == null) return 0
  if (pct <= -100) return 0          // zero result
  if (pct < -5) {                    // below average → 1-2 stars
    // linear: -100% → 0 stars, -5% → ~3 stars
    return Math.max(1, Math.round(3 + 3 * (pct / 100)))
  }
  if (pct <= 5) return 3             // about average
  // above average → 4-5 stars, +30% or more = 5 stars
  return Math.min(5, Math.round(3 + 2 * (pct / 30)))
}

const StarRatingDouble = ({ pctVsPersonal, pctVsGroup }) => {
  const yellowStars = starsFromPct(pctVsPersonal)  // vs user's own average
  const redStars    = starsFromPct(pctVsGroup)     // vs all users' average

  if (pctVsPersonal == null && pctVsGroup == null) return null

  return (
    <div style={{margin:'.5rem 0'}}>
      {/* Yellow stars - personal */}
      {pctVsPersonal != null && (
        <div style={{display:'flex',alignItems:'center',gap:'.3rem',marginBottom:'.2rem'}}>
          <div style={{display:'flex',gap:1}}>
            {[1,2,3,4,5].map(i => (
              <Star key={i} filled={i <= yellowStars} color="#FFD700" size={20} />
            ))}
          </div>
          <span style={{fontSize:'.72rem',color:'#FFD700',fontWeight:500}}>
            {pctVsPersonal > 0
              ? `${pctVsPersonal}% above your avg`
              : pctVsPersonal < 0
                ? `${Math.abs(pctVsPersonal)}% below your avg`
                : 'at your avg'}
          </span>
        </div>
      )}
      {/* Red stars - group */}
      {pctVsGroup != null && (
        <div style={{display:'flex',alignItems:'center',gap:'.3rem'}}>
          <div style={{display:'flex',gap:1}}>
            {[1,2,3,4,5].map(i => (
              <Star key={i} filled={i <= redStars} color="#ff4444" size={20} />
            ))}
          </div>
          <span style={{fontSize:'.72rem',color:'#ff4444',fontWeight:500}}>
            {pctVsGroup > 0
              ? `${pctVsGroup}% above group avg`
              : pctVsGroup < 0
                ? `${Math.abs(pctVsGroup)}% below group avg`
                : 'at group avg'}
          </span>
        </div>
      )}
    </div>
  )
}

// Star rating based on group comparison
const StarRating = ({ pctVsGroup }) => {
  if (pctVsGroup == null) return null
  // pctVsGroup: positive = better than group avg, negative = worse
  let stars, label
  if (pctVsGroup >= 0)        { stars = 5; label = 'Above group average' }
  else if (pctVsGroup >= -10) { stars = 4; label = 'Near group average' }
  else if (pctVsGroup >= -30) { stars = 3; label = 'Below group average' }
  else if (pctVsGroup >= -60) { stars = 2; label = 'Keep training!' }
  else if (pctVsGroup >= -80) { stars = 1; label = 'Early stage' }
  else                        { stars = 0; label = 'Train more!' }

  return (
    <div style={{display:'flex',alignItems:'center',gap:'.5rem',margin:'.3rem 0'}}>
      <span style={{fontSize:'1.3rem',letterSpacing:'2px'}}>
        {Array.from({length:5}, (_,i) => (
          <span key={i} style={{
            color: '#FFD700',
            opacity: i < stars ? 1 : 0.15,
          }}>★</span>
        ))}
      </span>
      <span style={{fontSize:'.75rem',color:'var(--muted)'}}>{label}</span>
    </div>
  )
}

// Scientific notation for physics table: 3.4e-8
const sciNote = (v) => {
  if (v == null) return '—'
  if (v === 0) return '0'
  const a = Math.abs(v)
  const exp = Math.floor(Math.log10(a))
  const m = (v / Math.pow(10, exp)).toFixed(3).replace(/\.?0+$/, '')
  return `${m}e${exp > 0 ? '+' : ''}${exp}`
}
import { API } from '../config'

const VAR_NAMES = {
  J:                'Inertia_total',
  alpha:            'Angular Acceleration (α)',
  phi_total:        'Angular Displacement (θ)',
  omega_max:        'Final Angular Velocity (ω)',
  omega_avg:        'Average Angular Velocity',
  M_res:            'Braking Torque (τ_f)',
  M_motor_accel:    'Driving Torque (τ_d)',
  M_motor_const:    'Constant Motion Torque',
  M_avg_active:     'Average Torque (active)',
  F_accel:          'Driving Force (F)',
  F_const:          'Constant Motion Force',
  F_avg_active:     'Average Driving Force',
  F_max:            'Maximum Driving Force',
  E_kin_max:        'Rotational Energy (peak)',
  E_kin_const:      'Final Rotational Energy',
  E_kin_avg_active: 'Average Rotational Energy',
  P_peak:           'Inst. Power (peak)',
  P_const:          'Constant Motion Power',
  P_avg:            'Average Power',
  W_total:          'Total Rotational Work (W)',
  L_ang:            'Angular Momentum (L)',
  t_total:          'Time (t)',
}

// Each row has a minimum plan tier that unlocks it.
//   pro      → inertia, kinematics, force, energy, power, work
//   ultimate → everything above PLUS torque + angular momentum
// (Master always sees every row.) Easy to re-assign a row by changing its tier.
const VARS = [
  ['J','kg·m²','pro'],
  ['alpha','rad/s²','pro'],
  ['phi_total','rad','pro'],
  ['omega_max','rad/s','pro'],
  ['omega_avg','rad/s','pro'],
  ['F_accel','N','pro'],
  ['F_const','N','pro'],
  ['F_avg_active','N','pro'],
  ['F_max','N','pro'],
  ['E_kin_max','J','pro'],
  ['E_kin_const','J','pro'],
  ['E_kin_avg_active','J','pro'],
  ['P_peak','W','pro'],
  ['P_const','W','pro'],
  ['P_avg','W','pro'],
  ['W_total','J','pro'],
  // Ultimate-only: torque + angular momentum
  ['M_res','Nm','ultimate'],
  ['M_motor_accel','Nm','ultimate'],
  ['M_motor_const','Nm','ultimate'],
  ['M_avg_active','Nm','ultimate'],
  ['L_ang','kg·m²/s','ultimate'],
]

const LABELS = {
  rotation_deg: ['Rotation', ''],
  force_N:      ['Force', 'amber'],
  power_W:      ['Power', 'blue'],
  work_J:       ['Energy (E)', 'yellow'],
  planck_freq_Hz: ['Planck Hz', 'red'],
}

export default function PhysicsCard({ msg, result, jobId, isPaid, showTable = true, master = false, medium }) {
  const [showPhysTable, setShowPhysTable] = useState(false)
  const [showBrainInfo, setShowBrainInfo] = useState(false)
  if (!msg && !result) return null

  return (
    <div className="phys-card">
      <div className="card-title">Physics Result</div>
      {msg?.warning && (
        <div style={{background:'rgba(255,68,68,.1)',border:'1px solid rgba(255,68,68,.3)',
          borderRadius:8,padding:'.5rem .8rem',color:'#f44',fontSize:'.8rem',marginBottom:'.75rem'}}>
          {msg.warning}
        </div>
      )}

      {/* Display values — free: rotation+time+velocity / pro: +power+work */}
      <div className="phys-display">
        {/* Rotation in degrees — always (phi_deg, else computed from phi_total) */}
        {(() => {
          const c = result?.ideal || result?.air || result?.water || {}
          const deg = (msg?.display?.phi_deg != null)
            ? +msg.display.phi_deg
            : (c.phi_total != null ? Math.abs(c.phi_total * 180 / Math.PI) : null)
          return deg != null ? (
            <div className="phys-val-box">
              <div className="pv">{deg.toFixed(2)}°</div>
              <div className="pl">Rotation</div>
            </div>
          ) : null
        })()}
        {/* Time — always (use any available case) */}
        {(() => {
          const c = result?.ideal || result?.air || result?.water || {}
          return c.t_total != null ? (
            <div className="phys-val-box">
              <div className="pv">{(+c.t_total).toFixed(1)}s</div>
              <div className="pl">Time</div>
            </div>
          ) : null
        })()}
        {/* Velocity = rotation/time — always */}
        {(() => {
          const c = result?.ideal || result?.air || result?.water || {}
          return (c.phi_total != null && c.t_total > 0) ? (
            <div className="phys-val-box blue">
              <div className="pv">
                {(Math.abs(c.phi_total * 180 / Math.PI) / c.t_total).toFixed(3)} °/s
              </div>
              <div className="pl">Avg Velocity</div>
            </div>
          ) : null
        })()}
        {/* Angular acceleration (α) — Excel Step 4, shown to all users */}
        {(() => {
          const c = result?.ideal || result?.air || result?.water || {}
          const a = c.alpha
          if (a == null || a === 0) return null
          const exp = Math.floor(Math.log10(Math.abs(a)))
          const man = (a / Math.pow(10, exp)).toFixed(2)
          return (
            <div className="phys-val-box">
              <div className="pv">{man} × 10<sup>{exp}</sup> <span style={{fontSize:'.5em',opacity:.8}}>rad/s²</span></div>
              <div className="pl">Angular accel. (α)</div>
            </div>
          )
        })()}
        {/* PRO only: Power (use any available case) */}
        {isPaid && (() => {
          // Pick the case the backend used for Work (match its W_total) so
          // Avg Power comes from the SAME medium — e.g. underwater → water power.
          const eJ = msg?.display?.energy_J != null ? parseFloat(msg.display.energy_J) : null
          const derived = eJ != null
            ? ['water','air','ideal'].find(k => result?.[k]?.W_total != null &&
                Math.abs(result[k].W_total - eJ) / (result[k].W_total || 1) < 0.05)
            : null
          const med = msg?.display?.medium || derived || medium
          const c = result?.[med] || result?.air || result?.ideal || result?.water || {}
          return c.P_avg != null ? (
            <div className="phys-val-box" style={{borderColor:'rgba(0,255,136,.3)'}}>
              <div className="pv" style={{color:'var(--green)'}}>{fmtPower(c.P_avg)}</div>
              <div className="pl">Avg Power</div>
            </div>
          ) : null
        })()}
        {isPaid && msg?.display?.energy_J != null && (
          <div className="phys-val-box">
            <div className="pv">{fmtSI(parseFloat(msg.display.energy_J), 'J')}</div>
            <div className="pl">Work</div>
          </div>
        )}
        {isPaid && msg?.display?.energy_J != null && (() => {
          const eV = parseFloat(msg.display.energy_J) / 1.602176634e-19
          if (!isFinite(eV) || eV <= 0) return null
          const exp = Math.floor(Math.log10(eV))
          const mant = (eV / Math.pow(10, exp)).toFixed(3)
          return (
            <div className="phys-val-box" style={{minWidth:200}}>
              <div className="pv">{mant} × 10<sup>{exp}</sup> eV</div>
              <div className="pl">Work (eV)</div>
            </div>
          )
        })()}
        {/* Lajtner Time — all plans (gated by build_user_message) */}
        {msg?.display?.lajtner_time_s != null && (
          <div className="phys-val-box" style={{borderColor:'rgba(255,136,0,.3)'}}>
            <div className="pv" style={{color:'var(--amber)'}}>{(+msg.display.lajtner_time_s).toFixed(3)} s</div>
            <div className="pl">Lajtner Time{msg?.display?.medium ? ` · in ${msg.display.medium}` : ''}</div>
          </div>
        )}
        {/* Lajtner Jerk — Pro + Ultimate, shown to user in degrees/s³ */}
        {msg?.display?.lajtner_jerk_deg != null && (() => {
          const j = +msg.display.lajtner_jerk_deg
          if (!isFinite(j) || j === 0) return null
          const exp = Math.floor(Math.log10(Math.abs(j)))
          const man = (j / Math.pow(10, exp)).toFixed(2)
          return (
            <div className="phys-val-box" style={{borderColor:'rgba(255,136,0,.3)'}}>
              <div className="pv" style={{color:'var(--amber)'}}>{man} × 10<sup>{exp}</sup> <span style={{fontSize:'.5em',opacity:.8}}>°/s³</span></div>
              <div className="pl">Lajtner Jerk{msg?.display?.medium ? ` · in ${msg.display.medium}` : ''}</div>
            </div>
          )
        })()}
        {/* Lajtner Yank — Pro + Ultimate (N/s) */}
        {msg?.display?.lajtner_yank_ns != null && (() => {
          const y = +msg.display.lajtner_yank_ns
          if (!isFinite(y) || y === 0) return null
          const exp = Math.floor(Math.log10(Math.abs(y)))
          const man = (y / Math.pow(10, exp)).toFixed(2)
          return (
            <div className="phys-val-box" style={{borderColor:'rgba(255,136,0,.3)'}}>
              <div className="pv" style={{color:'var(--amber)'}}>{man} × 10<sup>{exp}</sup> <span style={{fontSize:'.5em',opacity:.8}}>N/s</span></div>
              <div className="pl">Lajtner Yank{msg?.display?.medium ? ` · in ${msg.display.medium}` : ''}</div>
            </div>
          )
        })()}
      </div>

      {/* Jerk & Yank descriptions */}
      {(msg?.display?.lajtner_jerk_deg != null || msg?.display?.lajtner_yank_ns != null) && (
        <div style={{fontSize:'.75rem',color:'var(--muted)',margin:'.3rem 0 .5rem',lineHeight:1.55}}>
          {msg?.display?.lajtner_yank_ns != null && (
            <><strong style={{color:'var(--amber)'}}>Lajtner Yank</strong>: how fast the thought force increases (N/s).<br/></>
          )}
          {msg?.display?.lajtner_jerk_deg != null && (
            <><strong style={{color:'var(--amber)'}}>Lajtner Jerk</strong>: how fast the object's acceleration caused by thought force changes (°/s³).
            {msg?.display?.lajtner_yank_ns != null && ' For an object of constant mass, it equals the Lajtner Yank divided by the mass.'}</>
          )}
        </div>
      )}

      <LajtnerStats />

      {isPaid && msg?.display?.energy_J != null && (() => {
        const eV = parseFloat(msg.display.energy_J) / 1.602176634e-19
        if (!isFinite(eV) || eV <= 0) return null
        const exp = Math.floor(Math.log10(eV))
        const mant = (eV / Math.pow(10, exp)).toFixed(3)
        return (
          <div style={{fontSize:'.78rem',color:'var(--muted)',margin:'.5rem 0 0',lineHeight:1.55}}>
            Work in eV = Work(J) ÷ 1.602×10<sup>-19</sup> = {mant} × 10<sup>{exp}</sup> eV.<br/>
            For scale: dropping a single tiny grain of sand from ~1 m (≈39 in) reaches energy on the order of 10<sup>10</sup> eV.
          </div>
        )
      })()}


      {/* Lajtner Resonance prominent banner - always shown */}
      {msg?.display?.planck_freq_Hz != null && (
        <div style={{
          background:'rgba(255,136,0,.1)',
          border:'2px solid rgba(255,136,0,.4)',
          borderRadius:10, padding:'.75rem 1rem',
          marginBottom:'.75rem', textAlign:'center'
        }}>
          <div style={{fontSize:'.75rem',color:'var(--muted)',marginBottom:'.2rem'}}>
            Lajtner Resonance (based on Planck constant)
          </div>
          <div style={{fontSize:'1.6rem',fontWeight:800,color:'var(--amber)',letterSpacing:'.02em'}}>
            {fmtLR(msg.display.planck_freq_raw || msg.display.planck_freq_Hz)}
          </div>
          <div style={{fontSize:'.7rem',color:'var(--dim)',marginTop:'.2rem'}}>
            f = E/h &nbsp;·&nbsp; h = 6.63×10⁻³⁴ J·s
          </div>

          {/* Theoretical Model — disclaimer + Version 1 & 2 */}
          {(() => {
            const freqVal = msg.display.planck_freq_raw || msg.display.planck_freq_Hz
            const k = lrExponent(freqVal)
            const t1 = brainPhotonTime(freqVal)        // Version 1: 1 quantum/s/cell
            const t2 = t1 / F_SOURCE                   // Version 2: 800 quanta/s/cell
            const years1 = t1 / (365.25 * 86400)
            const years2 = t2 / (365.25 * 86400)
            const fmtYears = (y) => {
              if (y >= 1e6) return y.toExponential(2) + ' years'
              return y.toLocaleString(undefined,{maximumFractionDigits:0}) + ' years'
            }
            return (
              <div style={{marginTop:'.55rem',paddingTop:'.55rem',
                borderTop:'1px dashed rgba(255,136,0,.3)',
                fontSize:'.78rem',color:'var(--text)',lineHeight:1.7,textAlign:'left'}}>
                <div style={{display:'flex',alignItems:'center',gap:'.4rem',marginBottom:'.4rem'}}>
                  <strong style={{fontSize:'.85rem'}}>A Theoretical Model</strong>
                  <span onClick={() => setShowBrainInfo(true)}
                    title="How is this calculated?"
                    style={{cursor:'pointer',display:'inline-flex',alignItems:'center',
                      padding:'.15rem .5rem',borderRadius:12,
                      fontSize:'.7rem',fontWeight:600,
                      background:'var(--bg3)',border:'1px solid var(--border)',color:'var(--amber)'}}>
                    more info
                  </span>
                </div>
                <span style={{color:'var(--muted)'}}>
                  Lajtner Resonance shows the energy of a theoretical photon that doesn&apos;t exist.
                  The brain can&apos;t emit it; it&apos;s only used for the calculation.
                  The brain usually emits 0.1–300 Hz and reaches 800 Hz only in certain diseases.
                  We used 800 Hz because the brain is still capable of it.
                </span><br/><br/>
                <span style={{color:'var(--muted)'}}>
                  <strong style={{color:'var(--text)'}}>Version 1:</strong>{' '}
                  If every brain cell emits an 800 Hz quantum once per second, it would take about{' '}
                  <strong style={{color:'var(--amber)'}}>{fmtYears(years1)}</strong>{' '}
                  to produce this energy.
                </span><br/>
                <span style={{color:'var(--muted)'}}>
                  <strong style={{color:'var(--text)'}}>Version 2:</strong>{' '}
                  If every brain cell emits one quantum per oscillation cycle, that&apos;s 800 times per second.
                  Then it wouldn&apos;t take nearly as many years, but it would still take a few decades:{' '}
                  <strong style={{color:'var(--amber)'}}>{fmtYears(years2)}</strong>.
                </span><br/><br/>
                <em style={{color:'var(--green)',fontSize:'.82rem'}}>
                  For you, though, the star starts spinning after just a few minutes.
                  This is the hidden power of your mind.
                </em>
              </div>
            )
          })()}
        </div>
      )}

      {/* LR explanation — your result / higher is better */}
      {msg?.display?.planck_freq_Hz != null && (
        <div style={{fontSize:'.82rem',color:'var(--muted)',padding:'.5rem .75rem',
          background:'rgba(255,136,0,.05)',border:'1px solid rgba(255,136,0,.15)',
          borderRadius:6,marginBottom:'.5rem',lineHeight:1.7}}>
          <strong style={{color:'var(--amber)'}}>Lajtner Resonance</strong> (based on Planck constant): f = E/h<br/>
          Your result: <strong style={{color:'var(--amber)'}}>
            {fmtLR(msg.display.planck_freq_raw || msg.display.planck_freq_Hz)}
          </strong>{' '}
          <span>— higher is better (example: 1L&nbsp;+20R &lt; 2L&nbsp;+20R, and 1L&nbsp;+20R ≪ 1L&nbsp;+21R).</span><br/>
          <em style={{color:'var(--green)'}}>This is a special directed intent energy that you have.</em>
        </div>
      )}

      {/* Power verdict: weak / strong vs average */}
      {msg?.power_verdict && (
        <div style={{
          padding:'.6rem 1rem', borderRadius:8, marginBottom:'.75rem',
          textAlign:'center', fontWeight:600, fontSize:'.9rem',
          background: msg.power_class === 'high' ? 'rgba(0,255,136,.1)' : 'rgba(255,136,0,.1)',
          border: `1px solid ${msg.power_class === 'high' ? 'rgba(0,255,136,.3)' : 'rgba(255,136,0,.3)'}`,
          color: msg.power_class === 'high' ? 'var(--green)' : 'var(--amber)'
        }}>
          {msg.power_class === 'high' ? '💪 ' : '📊 '}{msg.power_verdict}
        </div>
      )}

      {/* Double star rating: yellow=personal, red=group */}
      <StarRatingDouble
        pctVsPersonal={msg?.pct_vs_personal_avg != null ? parseFloat(msg.pct_vs_personal_avg) : (msg?.pct_vs_avg != null ? parseFloat(msg.pct_vs_avg) : null)}
        pctVsGroup={msg?.pct_vs_group_avg != null ? parseFloat(msg.pct_vs_group_avg) : null}
      />
      {/* Group ranking message only */}
      {msg?.group_message && (
        <div style={{fontSize:'.8rem',color:'var(--muted)',margin:'.25rem 0'}}>
          {String(msg.group_message || "").replace(/[🏆🥈🥉]/g, "").trim()}
          {msg.pct_vs_group_avg != null && (
            <span style={{color: msg.pct_vs_group_avg >= 0 ? 'var(--green)' : 'var(--amber)',
              marginLeft:'.4rem',fontWeight:600}}>
              ({msg.pct_vs_group_avg > 0 ? '+' : ''}{msg.pct_vs_group_avg}%)
            </span>
          )}
        </div>
      )}

      {/* Physics variables table.
          - Master  : full table, Ideal / Air / Water columns, every row.
          - Ultimate: the user's own medium only (air OR water), every row.
          - Pro     : the user's own medium only, pro rows (no torque / ang. momentum).
          - Basic   : no advanced table. */}
      {result && (result.air || result.ideal) && (() => {
        // effective tier
        let plan = 'basic'
        try { plan = (JSON.parse(localStorage.getItem('wt_user') || '{}').plan) || 'basic' } catch {}
        const tier = master ? 'ultimate' : plan
        if (tier !== 'pro' && tier !== 'ultimate') return null   // basic: no table

        const med  = (medium === 'water' || medium === 'air') ? medium : 'air'
        const userCase = result[med] || result.air || result.water || {}
        // A value we don't have a real figure for comes back as 0 — don't show a
        // misleading "0" row. Hide any row whose shown value(s) are all 0 / empty.
        const isZero = x => x == null || x === 0
        const shownVals = v => master
          ? [result.ideal?.[v], result.air?.[v], result.water?.[v]]
          : [userCase[v]]
        const rows = VARS
          .filter(([, , t]) => tier === 'ultimate' ? true : t === 'pro')
          .filter(([v]) => !shownVals(v).every(isZero))

        return (
          <>
            <button className="btn btn-secondary btn-sm"
              style={{marginTop:'.6rem'}}
              onClick={() => setShowPhysTable(v => !v)}>
              {showPhysTable ? 'Hide table' : 'Show all variables'}
            </button>
            {showPhysTable && (
              <div className="phys-tbl-wrap">
                <table className="phys-tbl">
                  <thead>
                    <tr>
                      <th>#</th><th>Variable</th><th>Unit</th>
                      {master ? (
                        <>
                          <th className="ideal">Ideal</th>
                          <th className="air">Air</th>
                          <th className="water">Water</th>
                        </>
                      ) : (
                        <th className={med === 'water' ? 'water' : 'air'}>
                          {med === 'water' ? 'Water' : 'Air'}
                        </th>
                      )}
                    </tr>
                  </thead>
                  <tbody>
                    {rows.map(([v, u], i) => (
                      <tr key={v}>
                        <td style={{color:'#334155'}}>{i+1}</td>
                        <td>{VAR_NAMES[v] || v}</td>
                        <td style={{color:'#334155'}}>{u}</td>
                        {master ? (
                          <>
                            <td className="ideal">{sciNote(result.ideal?.[v])}</td>
                            <td className="air">{sciNote(result.air?.[v])}</td>
                            <td className="water">{sciNote(result.water?.[v])}</td>
                          </>
                        ) : (
                          <td className={med === 'water' ? 'water' : 'air'}>{sciNote(userCase[v])}</td>
                        )}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </>
        )
      })()}

      {/* Brain-photon impossibility — explanation popup */}
      {showBrainInfo && (() => {
        const freqPopup = msg?.display?.planck_freq_raw || msg?.display?.planck_freq_Hz
        const k = lrExponent(freqPopup)
        const t = freqPopup ? brainPhotonTime(freqPopup) : null
        return (
          <div onClick={e => e.target === e.currentTarget && setShowBrainInfo(false)}
            style={{position:'fixed',inset:0,zIndex:1200,background:'rgba(0,0,0,.65)',
              display:'flex',alignItems:'center',justifyContent:'center',padding:'1rem'}}>
            <div style={{background:'var(--bg2)',border:'1px solid var(--border)',borderRadius:14,
              width:'100%',maxWidth:520,padding:'1.4rem',position:'relative',maxHeight:'85vh',overflowY:'auto'}}>
              <button onClick={() => setShowBrainInfo(false)} style={{position:'absolute',top:10,right:14,
                background:'none',border:'none',color:'var(--muted)',fontSize:'1.1rem',cursor:'pointer'}}>✕</button>
              <h3 style={{marginBottom:'.6rem',color:'var(--amber)'}}>Why the brain can&apos;t emit this</h3>
              <div style={{fontSize:'.86rem',color:'var(--text)',lineHeight:1.7}}>
                <p style={{marginBottom:'.6rem'}}>
                  The human brain has about <strong>10<sup>11</sup> neurons</strong>. According to the
                  literature, the highest frequency a single neuron can emit is about{' '}
                  <strong>800 Hz</strong>.
                </p>
                <p style={{marginBottom:'.6rem'}}>
                  <strong>Simultaneous emission</strong> — if every neuron emitted one photon at the same instant:
                </p>
                <div style={{background:'var(--bg3)',borderRadius:8,padding:'.6rem .8rem',
                  fontFamily:'var(--font-mono)',fontSize:'.82rem',marginBottom:'.6rem'}}>
                  f<sub>combined</sub> = a × f<sub>source</sub> = 10<sup>11</sup> × 800 Hz = <strong>8×10<sup>13</sup> Hz</strong><br/>
                  E<sub>combined</sub> ≈ {E_COMBINED_EV.toFixed(4)} eV
                </div>
                <p style={{marginBottom:'.6rem'}}>
                  Your Lajtner Resonance is{' '}
                  <strong>{fmtLR(freqPopup)}</strong> Hz.
                  The time the whole brain would need to accumulate this frequency is:
                </p>
                <div style={{background:'var(--bg3)',borderRadius:8,padding:'.6rem .8rem',
                  fontFamily:'var(--font-mono)',fontSize:'.82rem',marginBottom:'.6rem'}}>
                  t = freq / (a × f<sub>source</sub>)
                  {' '}= {fmtLR(freqPopup)} / (10<sup>11</sup> × 800)<br/>
                  = <strong style={{color:'var(--amber)'}}>{t != null ? fmtDuration(t) : '—'}</strong>
                </div>
                <p style={{color:'var(--muted)',fontSize:'.8rem'}}>
                  Because that time is far beyond any real emission, a resonance this large cannot be produced
                  by ordinary brain photons — it reflects a special directed-intent energy.{' '}
                  <strong style={{color:'var(--green)'}}>It is a new fundamental interaction.</strong>
                </p>
              </div>
            </div>
          </div>
        )
      })()}
    </div>
  )
}