'use client';

import { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import { TeachingEmptyState, TeachingStep } from '../components/Teaching';

// Statuses after which a job never changes (finetune_contract.TERMINAL_STATUSES).
const TERMINAL = new Set(['succeeded', 'failed', 'cancelled']);
const POLL_MS = 5000;
// A job's events are read in the API's largest pages until the whole run is
// held, so the loss curve starts at step one; a poll, which holds the run
// already, reads a small page. The log lists the newest ones.
const EVENT_PAGE = 1000;
const EVENT_POLL_PAGE = 100;
const EVENT_LOG_SHOWN = 200;

// The create form's defaults and bounds mirror backend/schemas.py
// (FinetuneHyperparameters, FinetuneLora); the API is the authority and its
// 422 is shown as is when they drift.
const DEFAULTS = { n_epochs: 3, batch_size: 16, learning_rate: 0.0002, max_seq_length: 1024, rank: 16 };
const RANKS = [8, 16, 32, 64];

const LABELS = {
  validating_files: 'Validating',
  queued: 'Queued',
  running: 'Training',
  succeeded: 'Succeeded',
  failed: 'Failed',
  cancelled: 'Cancelled',
};

function fmtStamp(unix) {
  if (!unix) return '—';
  return new Date(unix * 1000).toLocaleString(undefined, {
    month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
  });
}

function fmtDuration(from, to) {
  if (!from) return null;
  const secs = Math.max(0, (to || Math.floor(Date.now() / 1000)) - from);
  const h = Math.floor(secs / 3600), m = Math.floor((secs % 3600) / 60);
  return h ? `${h} h ${m} min` : `${m} min ${secs % 60} s`;
}

/** A FastAPI error body as one readable line: `detail` is a string for the
 *  API's own refusals and a list for a 422 from request validation. */
export function errorText(body, status) {
  const detail = body?.detail;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) {
    return detail.map(d => {
      const where = (d.loc || []).filter(p => p !== 'body').join('.');
      return where ? `${where}: ${d.msg}` : d.msg;
    }).join('; ');
  }
  return `Request failed (HTTP ${status})`;
}

/** The latest training step among a job's events, for the progress bar. */
export function latestStep(events) {
  for (const e of events) {                       // newest first
    if (e.type === 'metrics' && e.data?.total_steps) return e.data;
  }
  return null;
}

/**
 * Training loss by step, oldest first, from a job's metrics events (which come
 * newest first). A step reported twice keeps its latest value.
 */
export function lossPoints(events) {
  const byStep = new Map();
  for (const e of events) {
    const d = e.type === 'metrics' ? e.data : null;
    if (!d || d.loss == null || d.current_step == null) continue;
    const loss = Number(d.loss);
    if (!Number.isFinite(loss) || byStep.has(d.current_step)) continue;
    byStep.set(d.current_step, loss);
  }
  return [...byStep].map(([step, loss]) => ({ step, loss })).sort((a, b) => a.step - b.step);
}

const fmtLoss = (v) => (Math.abs(v) >= 100 ? v.toFixed(0) : v.toFixed(Math.abs(v) >= 10 ? 2 : 4));

/**
 * One series, so no legend: the heading names it. The event log under it
 * carries the same numbers as text. The heading names the step range.
 */
function LossCurve({ points }) {
  const [hover, setHover] = useState(null);
  if (points.length < 2) return null;

  const W = 640, H = 180, L = 56, R = 12, T = 10, B = 26;
  const first = points[0].step, last = points[points.length - 1].step;
  let lo = Math.min(...points.map(p => p.loss)), hi = Math.max(...points.map(p => p.loss));
  if (hi === lo) { hi += 0.5; lo -= 0.5; }
  const pad = (hi - lo) * 0.08;
  lo -= pad; hi += pad;
  const x = (step) => L + ((step - first) / Math.max(1, last - first)) * (W - L - R);
  const y = (loss) => T + (1 - (loss - lo) / (hi - lo)) * (H - T - B);
  const ticks = [0, 0.5, 1].map(f => lo + f * (hi - lo));
  const tickDigits = hi - lo >= 1 ? 2 : hi - lo >= 0.1 ? 3 : 4;
  const end = points[points.length - 1];

  const onMove = (e) => {
    const box = e.currentTarget.getBoundingClientRect();
    const sx = ((e.clientX - box.left) / box.width) * W;
    let best = points[0];
    for (const p of points) if (Math.abs(x(p.step) - sx) < Math.abs(x(best.step) - sx)) best = p;
    setHover(best);
  };

  return (
    <figure className="ft-curve">
      <figcaption>
        Training loss <span className="dim">· steps {first}–{last}</span>
      </figcaption>
      <svg viewBox={`0 0 ${W} ${H}`} role="img"
        aria-label={`Training loss from ${fmtLoss(points[0].loss)} at step ${first} to ${fmtLoss(end.loss)} at step ${last}`}
        onMouseMove={onMove} onMouseLeave={() => setHover(null)}>
        {ticks.map((t, i) => (
          <g key={i}>
            <line x1={L} x2={W - R} y1={y(t)} y2={y(t)} className="ft-curve-grid" />
            <text x={L - 8} y={y(t)} className="ft-curve-axis" textAnchor="end" dominantBaseline="middle">{t.toFixed(tickDigits)}</text>
          </g>
        ))}
        <text x={L} y={H - 6} className="ft-curve-axis">step {first}</text>
        <text x={W - R} y={H - 6} className="ft-curve-axis" textAnchor="end">step {last}</text>
        <polyline className="ft-curve-line" points={points.map(p => `${x(p.step)},${y(p.loss)}`).join(' ')} />
        <circle className="ft-curve-dot" cx={x(end.step)} cy={y(end.loss)} r="4" />
        {hover && (
          <g>
            <line x1={x(hover.step)} x2={x(hover.step)} y1={T} y2={H - B} className="ft-curve-cross" />
            <circle className="ft-curve-dot" cx={x(hover.step)} cy={y(hover.loss)} r="4" />
          </g>
        )}
        <rect x={L} y={T} width={W - L - R} height={H - T - B} fill="transparent" />
      </svg>
      <div className="playground-hint ft-curve-readout" aria-live="polite">
        {hover ? `Step ${hover.step} · loss ${fmtLoss(hover.loss)}` : `Latest: step ${end.step} · loss ${fmtLoss(end.loss)}`}
      </div>
    </figure>
  );
}

/**
 * Finetuning in the dashboard (#204): create a job, watch it, cancel it,
 * download the adapter. Everything goes through /v1/fine_tuning/* with the
 * dashboard's session, the same routes the API guide documents, so what a
 * user does here is what their script would do.
 *
 * A job runs under the org selected in the sidebar: only that org's runners
 * are offered it, and a user in several orgs has to name one.
 */
export default function Finetune({ backend, getHeaders, catalog, orgId, orgName }) {
  const bases = useMemo(() => catalog.filter(m => m.finetunable), [catalog]);

  const [jobs, setJobs] = useState([]);
  const [loaded, setLoaded] = useState(false);
  const [listError, setListError] = useState('');
  const [chosenId, setChosenId] = useState(null);
  // Events are kept with the job they belong to, so switching jobs never
  // shows the previous job's log while the new one loads.
  const [eventLog, setEventLog] = useState({ jobId: null, data: [] });
  // The ids already held, read by loadEvents to stop paging at the first one.
  const heldEvents = useRef(eventLog);
  useEffect(() => { heldEvents.current = eventLog; }, [eventLog]);
  const [formOpen, setFormOpen] = useState(null);     // null = not chosen yet

  // Derived rather than set from an effect: the newest job until one is
  // picked, and the form open by default only when there is nothing to show.
  const selectedId = chosenId ?? jobs[0]?.id ?? null;
  const selected = jobs.find(j => j.id === selectedId) || null;
  const showForm = formOpen ?? (loaded && jobs.length === 0);
  const events = eventLog.jobId === selectedId ? eventLog.data : [];

  const authOnly = useCallback(() => {
    const h = { ...getHeaders() };
    delete h['Content-Type'];
    return h;
  }, [getHeaders]);

  // Fetches return promises; state is set only in their callbacks.
  const loadJobs = useCallback(() => (
    fetch(`${backend}/v1/fine_tuning/jobs?limit=100`, { headers: getHeaders() })
      .then(async res => ({ res, body: await res.json().catch(() => ({})) }))
      .then(({ res, body }) => {
        if (!res.ok) { setListError(errorText(body, res.status)); return; }
        setJobs(body.data || []);
        setListError('');
      }, () => setListError('Could not reach the backend.'))
      .finally(() => setLoaded(true))
  ), [backend, getHeaders]);

  // Pages back (newest first) until an event already held, or the start of
  // the job: the first load reads the whole run, a poll reads only what is new.
  const loadEvents = useCallback(async (jobId) => {
    if (!jobId) return;
    const held = heldEvents.current.jobId === jobId ? heldEvents.current.data : [];
    const known = new Set(held.map(e => e.id));
    const fresh = [];
    let after = null;
    try {
      for (;;) {
        const limit = known.size ? EVENT_POLL_PAGE : EVENT_PAGE;
        const query = `limit=${limit}${after ? `&after=${encodeURIComponent(after)}` : ''}`;
        const res = await fetch(`${backend}/v1/fine_tuning/jobs/${jobId}/events?${query}`, { headers: getHeaders() });
        if (!res.ok) return;
        const body = await res.json();
        const page = body.data || [];
        const stop = page.findIndex(e => known.has(e.id));
        fresh.push(...(stop === -1 ? page : page.slice(0, stop)));
        if (stop !== -1 || !body.has_more || page.length === 0) break;
        after = page[page.length - 1].id;
      }
    } catch {
      return;
    }
    // Two loads can overlap (a poll and a cancel): merge by id.
    setEventLog(prev => {
      const base = prev.jobId === jobId ? prev.data : [];
      const have = new Set(base.map(e => e.id));
      return { jobId, data: [...fresh.filter(e => !have.has(e.id)), ...base] };
    });
  }, [backend, getHeaders]);

  useEffect(() => { loadJobs(); }, [loadJobs]);
  useEffect(() => { loadEvents(selectedId); }, [selectedId, loadEvents]);

  // Poll only while something can still change.
  const anyActive = jobs.some(j => !TERMINAL.has(j.status));
  useEffect(() => {
    if (!anyActive) return undefined;
    const t = setInterval(() => {
      loadJobs();
      if (selected && !TERMINAL.has(selected.status)) loadEvents(selected.id);
    }, POLL_MS);
    return () => clearInterval(t);
  }, [anyActive, loadJobs, loadEvents, selected]);

  const setSelectedId = setChosenId;
  const setShowForm = (v) => setFormOpen(typeof v === 'function' ? v(showForm) : v);

  const onCreated = (job) => {
    setJobs(prev => [job, ...prev.filter(j => j.id !== job.id)]);
    setChosenId(job.id);
    setFormOpen(false);
  };

  // A cancel makes the job terminal, which stops polling, so fetch its events
  // here or the log never shows the final "Job cancelled by user".
  const onChanged = (job) => {
    setJobs(prev => prev.map(j => (j.id === job.id ? job : j)));
    loadEvents(job.id);
  };

  return (
    <div>
      <div className="ft-actions" style={{ marginBottom: '1rem' }}>
        <button className="btn primary" onClick={() => setShowForm(v => !v)}>
          {showForm ? 'Close form' : '+ New finetuning job'}
        </button>
        <button className="btn" onClick={loadJobs}>Refresh</button>
      </div>

      {listError && <div className="panel alert">{listError}</div>}

      {showForm && (
        <CreateForm
          backend={backend}
          getHeaders={getHeaders}
          authOnly={authOnly}
          bases={bases}
          catalogLoaded={catalog.length > 0}
          orgId={orgId}
          orgName={orgName}
          onCreated={onCreated}
        />
      )}

      {loaded && jobs.length === 0 && !showForm && (
        <TeachingEmptyState title="Train your first adapter">
          <TeachingStep n={1}>Prepare a chat-JSONL file: one <span className="mono">{'{"messages": [...]}'}</span> per line, at least 10 lines.</TeachingStep>
          <TeachingStep n={2}>Click <strong>New finetuning job</strong>, pick a base model and the file.</TeachingStep>
          <TeachingStep n={3}>Watch it validate, queue and train here, then download the adapter.</TeachingStep>
        </TeachingEmptyState>
      )}

      {jobs.length > 0 && (
        <div className="ft-layout">
          <div className="batch-rail">
            {jobs.map(j => (
              <button
                key={j.id}
                className={`batch-rail-item ${selectedId === j.id ? 'selected' : ''}`}
                onClick={() => setSelectedId(j.id)}
              >
                <div className="batch-rail-top">
                  <span className="mono batch-rail-id">{j.suffix || j.id}</span>
                  <span className="batch-rail-time">{fmtStamp(j.created_at)}</span>
                </div>
                <span className={`badge ${j.status}`}>{LABELS[j.status] || j.status}</span>
              </button>
            ))}
          </div>
          {selected && (
            <JobView
              key={selected.id}
              job={selected}
              events={events}
              backend={backend}
              getHeaders={getHeaders}
              authOnly={authOnly}
              onChanged={onChanged}
            />
          )}
        </div>
      )}
    </div>
  );
}

function CreateForm({ backend, getHeaders, authOnly, bases, catalogLoaded, orgId, orgName, onCreated }) {
  const [model, setModel] = useState('');
  const [files, setFiles] = useState([]);
  const [fileId, setFileId] = useState('');
  const [upload, setUpload] = useState(null);
  const [suffix, setSuffix] = useState('');
  const [hp, setHp] = useState({ ...DEFAULTS });
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const fileInput = useRef(null);

  const effectiveModel = model || bases[0]?.id || '';

  useEffect(() => {
    fetch(`${backend}/v1/files`, { headers: getHeaders() })
      .then(res => (res.ok ? res.json() : null))
      .then(body => {
        if (!body) return;
        setFiles((body.data || [])
          .filter(f => f.purpose === 'fine-tune')
          .sort((a, b) => b.created_at - a.created_at));
      }, () => { /* the picker stays empty; upload still works */ });
  }, [backend, getHeaders]);

  const setNum = (key) => (e) => setHp(prev => ({ ...prev, [key]: e.target.value }));

  const submit = async (e) => {
    e.preventDefault();
    setError('');
    if (!effectiveModel) { setError('Pick a base model.'); return; }
    if (!upload && !fileId) { setError('Choose a dataset file, or upload one.'); return; }

    let trainingFile = fileId;
    try {
      if (upload) {
        setBusy('Uploading the dataset…');
        const form = new FormData();
        form.append('file', upload);
        form.append('purpose', 'fine-tune');
        const res = await fetch(`${backend}/v1/files`, { method: 'POST', headers: authOnly(), body: form });
        const body = await res.json().catch(() => ({}));
        if (!res.ok) { setError(`Upload: ${errorText(body, res.status)}`); return; }
        trainingFile = body.id;
        // Keep the uploaded file selected, so a retry after a failed create
        // (a 429 from the active-job cap, say) reuses it instead of uploading again.
        setFiles(prev => [body, ...prev.filter(f => f.id !== body.id)]);
        setFileId(body.id);
        setUpload(null);
        if (fileInput.current) fileInput.current.value = '';
      }

      setBusy('Creating the job…');
      const payload = {
        model: effectiveModel,
        training_file: trainingFile,
        hyperparameters: {
          n_epochs: Number(hp.n_epochs),
          batch_size: Number(hp.batch_size),
          learning_rate: Number(hp.learning_rate),
          max_seq_length: Number(hp.max_seq_length),
        },
        lora: { rank: Number(hp.rank) },
      };
      if (orgId) payload.organization_id = orgId;
      const cleanSuffix = suffix.replace(/^-+/, ''); // the server also rejects a leading hyphen
      if (cleanSuffix) payload.suffix = cleanSuffix;

      const res = await fetch(`${backend}/v1/fine_tuning/jobs`, {
        method: 'POST', headers: getHeaders(), body: JSON.stringify(payload),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) { setError(errorText(body, res.status)); return; }
      setUpload(null);
      if (fileInput.current) fileInput.current.value = '';
      onCreated(body);
    } catch {
      setError('Could not reach the backend.');
    } finally {
      setBusy('');
    }
  };

  return (
    <form className="panel" onSubmit={submit}>
      <div className="section-title">New finetuning job</div>
      <p className="playground-hint">
        Trains a LoRA adapter on your chat-JSONL file. Runs under <strong>{orgName || 'your organization'}</strong>:
        only that org&apos;s training workers can pick it up.
      </p>

      <div className="field">
        <label htmlFor="ft-model">Base model</label>
        {bases.length > 0 ? (
          <select id="ft-model" value={effectiveModel} onChange={e => setModel(e.target.value)}>
            {bases.map(m => (
              <option key={m.id} value={m.id}>{m.display_name || m.id} — {m.source_ref}</option>
            ))}
          </select>
        ) : (
          <p className="playground-hint warn">
            {catalogLoaded
              ? 'No model in the catalogue can be finetuned yet. An admin must pin a base to a commit and give it a chat template.'
              : 'Loading the catalogue…'}
          </p>
        )}
      </div>

      <div className="field">
        <label htmlFor="ft-upload">Dataset: upload a .jsonl file</label>
        <input id="ft-upload" ref={fileInput} type="file" accept=".jsonl,application/jsonl,application/json"
          onChange={e => { setUpload(e.target.files?.[0] || null); if (e.target.files?.[0]) setFileId(''); }} />
      </div>
      {files.length > 0 && (
        <div className="field">
          <label htmlFor="ft-file">…or reuse one you uploaded</label>
          <select id="ft-file" value={fileId} disabled={!!upload} onChange={e => setFileId(e.target.value)}>
            <option value="">—</option>
            {files.map(f => (
              <option key={f.id} value={f.id}>{f.filename} ({Math.ceil(f.bytes / 1024)} KB, {fmtStamp(f.created_at)})</option>
            ))}
          </select>
        </div>
      )}

      <div className="ft-grid">
        <div className="field">
          <label htmlFor="ft-epochs">Epochs (1–20)</label>
          <input id="ft-epochs" type="number" min="1" max="20" value={hp.n_epochs} onChange={setNum('n_epochs')} />
        </div>
        <div className="field">
          <label htmlFor="ft-batch">Batch size (1–256)</label>
          <input id="ft-batch" type="number" min="1" max="256" value={hp.batch_size} onChange={setNum('batch_size')} />
        </div>
        <div className="field">
          <label htmlFor="ft-lr">Learning rate</label>
          <input id="ft-lr" type="number" step="any" min="0" max="0.01" value={hp.learning_rate} onChange={setNum('learning_rate')} />
        </div>
        <div className="field">
          <label htmlFor="ft-seq">Max sequence length</label>
          <input id="ft-seq" type="number" min="128" max="8192" value={hp.max_seq_length} onChange={setNum('max_seq_length')} />
        </div>
        <div className="field">
          <label htmlFor="ft-rank">LoRA rank</label>
          <select id="ft-rank" value={hp.rank} onChange={setNum('rank')}>
            {RANKS.map(r => <option key={r} value={r}>{r}</option>)}
          </select>
        </div>
        <div className="field">
          <label htmlFor="ft-suffix">Name (optional)</label>
          <input id="ft-suffix" value={suffix} placeholder="e.g. support-bot" maxLength={40}
            onChange={e => setSuffix(e.target.value.toLowerCase().replace(/[^a-z0-9-]/g, ''))} />
        </div>
      </div>

      {error && <div className="panel alert" role="alert">{error}</div>}
      <button className="btn primary" type="submit" disabled={!!busy || bases.length === 0}>
        {busy || 'Start training'}
      </button>
    </form>
  );
}

function JobView({ job, events, backend, getHeaders, authOnly, onChanged }) {
  const [busy, setBusy] = useState('');
  const [actionError, setActionError] = useState('');
  const step = latestStep(events);
  const curve = lossPoints(events);
  const pct = step ? Math.min(100, Math.round((step.current_step / step.total_steps) * 100)) : null;
  const stats = job.training_file_stats;
  const err = job.error;
  const hasDetails = Array.isArray(err?.details) && err.details.length > 0;

  const cancel = async () => {
    if (!window.confirm('Cancel this job? A running job stops and its progress is lost.')) return;
    setBusy('cancel');
    setActionError('');
    try {
      const res = await fetch(`${backend}/v1/fine_tuning/jobs/${job.id}/cancel`, { method: 'POST', headers: getHeaders() });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) setActionError(errorText(body, res.status));
      else onChanged(body);
    } catch {
      setActionError('Could not reach the backend.');
    } finally {
      setBusy('');
    }
  };

  // The adapter is a file the owner can read; fetch it with the session's
  // bearer header (a plain link could not carry it) and save it as a zip.
  const download = async () => {
    const fileId = job.result_files?.[0];
    if (!fileId) return;
    setBusy('download');
    setActionError('');
    try {
      const res = await fetch(`${backend}/v1/files/${fileId}/content`, { headers: authOnly() });
      if (!res.ok) {
        setActionError(errorText(await res.json().catch(() => ({})), res.status));
        return;
      }
      const url = URL.createObjectURL(await res.blob());
      const a = document.createElement('a');
      a.href = url;
      // fine_tuned_model contains colons, which browsers and OSes rewrite differently.
      a.download = `${(job.fine_tuned_model || job.id).replace(/:/g, '_')}.zip`;
      a.click();
      URL.revokeObjectURL(url);
    } catch {
      setActionError('Could not reach the backend.');
    } finally {
      setBusy('');
    }
  };

  return (
    <div className="panel">
      <div className="page-actions" style={{ marginBottom: 0 }}>
        <div>
          <div className="section-title" style={{ marginBottom: '0.25rem' }}>{job.suffix || job.id}</div>
          <span className={`badge ${job.status}`}>{LABELS[job.status] || job.status}</span>
        </div>
        <div className="ft-actions">
          {job.status === 'succeeded' && job.result_files?.length > 0 && (
            <button className="btn primary" onClick={download} disabled={!!busy}>
              {busy === 'download' ? 'Downloading…' : 'Download adapter'}
            </button>
          )}
          {!TERMINAL.has(job.status) && (
            <button className="btn danger" onClick={cancel} disabled={!!busy}>
              {busy === 'cancel' ? 'Cancelling…' : 'Cancel job'}
            </button>
          )}
        </div>
      </div>

      {actionError && <div className="panel alert" role="alert" style={{ marginTop: '1rem' }}>{actionError}</div>}

      {job.status === 'running' && (
        <div style={{ marginTop: '1rem' }}>
          <div className="ft-progress"><div style={{ width: `${pct ?? 0}%` }} /></div>
          <div className="playground-hint">
            {step
              ? `Step ${step.current_step} of ${step.total_steps}${step.loss != null ? ` · loss ${Number(step.loss).toFixed(4)}` : ''}`
              : 'Starting the engine — the first step can take a few minutes while the base model loads.'}
          </div>
        </div>
      )}
      {curve.length > 1 && <LossCurve points={curve} />}
      {job.status === 'queued' && (
        <p className="playground-hint">Waiting for a training worker in this organization with enough free GPU memory.</p>
      )}

      {err && (
        <div className="panel alert" style={{ marginTop: '1rem' }}>
          {/* The message repeats the first detail line, so show only the code above the list. */}
          <strong>{err.code}</strong>{hasDetails ? null : <>: {err.message}</>}
          {hasDetails && (
            <>
              <ul className="ft-errors">
                {err.details.map((d, i) => (
                  <li key={i}>
                    <div>
                      {d.line ? <span className="mono">line {d.line}</span> : null}
                      {d.line ? ' · ' : null}<span className="mono">{d.code}</span>
                      {d.field ? <span className="dim"> ({d.field})</span> : null}: {d.message}
                    </div>
                    {d.hint && <div className="ft-fix">Fix: {d.hint}</div>}
                  </li>
                ))}
              </ul>
              {err.total_errors > err.details.length && (
                <p className="playground-hint">
                  Showing {err.details.length} of {err.total_errors} problems. Fix these and resubmit to see the rest.
                </p>
              )}
            </>
          )}
        </div>
      )}

      <dl className="ft-facts">
        <dt>Job</dt><dd className="mono">{job.id}</dd>
        <dt>Base model</dt><dd>{job.model} <span className="dim mono">({job.base_model?.source_ref})</span></dd>
        {job.fine_tuned_model && (<><dt>Adapter</dt><dd className="mono">{job.fine_tuned_model}</dd></>)}
        <dt>Settings</dt>
        <dd>
          {job.hyperparameters.n_epochs} epochs · batch {job.hyperparameters.batch_size} ·
          lr {job.hyperparameters.learning_rate} · rank {job.lora.rank} · max length {job.hyperparameters.max_seq_length}
        </dd>
        {stats && (
          <>
            <dt>Dataset</dt>
            <dd>
              {stats.n_examples ?? '—'} examples{stats.total_tokens != null ? ` · ${stats.total_tokens.toLocaleString()} tokens` : ''}
              {stats.token_count_method ? <span className="dim"> ({stats.token_count_method})</span> : null}
              {stats.n_truncated > 0 && (
                <div className="playground-hint warn">
                  {stats.n_truncated} example{stats.n_truncated === 1 ? ' is' : 's are'} longer than
                  the max sequence length ({stats.max_seq_length}) and will be cut short.
                </div>
              )}
            </dd>
          </>
        )}
        <dt>Created</dt><dd>{fmtStamp(job.created_at)}</dd>
        {job.started_at && (<><dt>Training time</dt><dd>{fmtDuration(job.started_at, job.finished_at)}</dd></>)}
      </dl>

      <div className="section-title">
        Events{events.length > EVENT_LOG_SHOWN && <span className="dim"> · newest {EVENT_LOG_SHOWN} of {events.length}</span>}
      </div>
      {events.length === 0 ? (
        <p className="playground-hint">No events yet.</p>
      ) : (
        <div className="ft-events">
          {events.slice(0, EVENT_LOG_SHOWN).map(e => (
            <div key={e.id} className={e.level === 'error' ? 'ft-ev-error' : e.level === 'warn' ? 'ft-ev-warn' : ''}>
              <span className="mono dim">{fmtStamp(e.created_at)}</span> {e.message}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
