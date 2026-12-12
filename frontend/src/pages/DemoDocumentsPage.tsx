import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Cloud,
  Download,
  FileText,
  Play,
  RefreshCw,
  ShieldAlert,
  CheckCircle2,
  AlertTriangle,
  Eye,
  XCircle,
} from 'lucide-react';
import { demoApi, errorMessage } from '../api/client';
import type { DemoDocumentItem, DemoDocumentRunStatus } from '../types';
import { Button, Card, Empty, Pill, Spinner, Modal, fmtDate } from '../components/ui';

const CATEGORY_FILTERS = [
  { id: 'all', label: 'All Documents' },
  { id: 'lease', label: 'Lease' },
  { id: 'fire_safety', label: 'Fire Safety' },
  { id: 'university_noc', label: 'University NOC' },
  { id: 'building_approval', label: 'Building Approval' },
  { id: 'faculty', label: 'Faculty' },
  { id: 'undertaking', label: 'Undertaking' },
  { id: 'infrastructure', label: 'Infrastructure' },
];

const SCENARIO_FILTERS = [
  { id: 'all', label: 'All Scenarios' },
  { id: 'valid', label: 'Valid' },
  { id: 'expired', label: 'Expired' },
  { id: 'incomplete', label: 'Incomplete' },
];

const CATEGORY_LABEL: Record<string, string> = {
  lease: 'Lease / Title Deed',
  fire_safety: 'Fire Safety',
  university_noc: 'University NOC',
  building_approval: 'Building Approval',
  faculty: 'Faculty Roster',
  undertaking: 'Undertaking / Affidavit',
  infrastructure: 'Infrastructure Evidence',
};

const OUTCOME_STYLE: Record<string, { label: string; tone: string }> = {
  validated: { label: 'Verified (Passed)', tone: 'emerald' },
  flagged: { label: 'Deficiency / Flagged', tone: 'rose' },
  manual_review: { label: 'Manual Review Required', tone: 'amber' },
  failed: { label: 'Verification Failed', tone: 'rose' },
  pending: { label: 'Pending', tone: 'slate' },
};

function fmtBytes(bytes?: number | null): string {
  if (!bytes || bytes <= 0) return '—';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export const DemoDocumentsPage: React.FC = () => {
  const [docs, setDocs] = useState<DemoDocumentItem[]>([]);
  const [storageBackend, setStorageBackend] = useState<string>('local-disk');
  const [r2Configured, setR2Configured] = useState<boolean>(false);
  const [category, setCategory] = useState<string>('all');
  const [scenario, setScenario] = useState<string>('all');
  const [loading, setLoading] = useState<boolean>(true);
  const [listError, setListError] = useState<string>('');
  const [activeDocId, setActiveDocId] = useState<string | null>(null);
  const [docErrors, setDocErrors] = useState<Record<string, string>>({});
  const [runs, setRuns] = useState<Record<string, DemoDocumentRunStatus>>({});
  const [inspectRun, setInspectRun] = useState<DemoDocumentRunStatus | null>(null);

  const loadList = useCallback(async () => {
    setLoading(true);
    setListError('');
    try {
      const res = await demoApi.list();
      setDocs(res.documents);
      setStorageBackend(res.storage_backend);
      setR2Configured(res.r2_configured);
    } catch (e) {
      setListError(errorMessage(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadList();
  }, [loadList]);

  const filteredDocs = useMemo(() => {
    return docs.filter((d) => {
      if (category !== 'all' && d.category !== category) return false;
      if (scenario !== 'all' && d.scenario !== scenario) return false;
      return true;
    });
  }, [docs, category, scenario]);

  const handleLoadAndVerify = async (doc: DemoDocumentItem) => {
    setActiveDocId(doc.id);
    setDocErrors((prev) => {
      const next = { ...prev };
      delete next[doc.id];
      return next;
    });
    try {
      const result = await demoApi.load(doc.id);
      setRuns((prev) => ({ ...prev, [doc.id]: result }));
      setDocs((prev) =>
        prev.map((d) =>
          d.id === doc.id
            ? {
                ...d,
                latest_run: {
                  run_id: result.run_id,
                  status: result.status,
                  verification_outcome: result.verification_outcome,
                  error_message: result.error_message,
                  updated_at: result.uploaded_at,
                },
              }
            : d
        )
      );
    } catch (e) {
      setDocErrors((prev) => ({ ...prev, [doc.id]: errorMessage(e) }));
    } finally {
      setActiveDocId(null);
    }
  };

  const handleInspect = async (docId: string) => {
    const cached = runs[docId];
    if (cached) {
      setInspectRun(cached);
      return;
    }
    try {
      const status = await demoApi.status(docId);
      setRuns((prev) => ({ ...prev, [docId]: status }));
      setInspectRun(status);
    } catch (e) {
      setDocErrors((prev) => ({ ...prev, [docId]: errorMessage(e) }));
    }
  };

  const handleDownload = async (doc: DemoDocumentItem) => {
    try {
      const info = await demoApi.downloadInfo(doc.id);
      if (info.mode === 'presigned' && info.download_url) {
        window.open(info.download_url, '_blank', 'noopener,noreferrer');
        return;
      }
      const blob = await demoApi.downloadStreamBlob(doc.id);
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = info.filename || `${doc.id}.bin`;
      a.click();
      URL.revokeObjectURL(url);
    } catch (e) {
      setDocErrors((prev) => ({ ...prev, [doc.id]: errorMessage(e) }));
    }
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-4 pb-2 border-b border-slate-200/70">
        <div>
          <div className="flex items-center gap-2 mb-1">
            <Cloud className="w-4 h-4 text-blue-700" />
            <span className="text-[11px] font-bold uppercase tracking-wider text-blue-700 font-mono">
              External Demo Registry • Cloudflare R2 Bridge
            </span>
          </div>
          <h1 className="text-2xl font-bold tracking-tight text-slate-900">Demo Documents</h1>
          <p className="text-sm text-slate-500 mt-0.5">
            On-demand verification from external R2 object storage. Only the selected file is fetched and analysed.
          </p>
        </div>
        <div className="flex items-center gap-2.5">
          <Pill tone={r2Configured ? 'emerald' : 'amber'}>
            Storage: {storageBackend === 'cloudflare-r2' ? 'Cloudflare R2 (Private)' : storageBackend}
          </Pill>
          <Button onClick={loadList} busy={loading}>
            <RefreshCw className="w-3.5 h-3.5" /> Refresh Registry
          </Button>
        </div>
      </div>

      {!r2Configured && (
        <div className="p-3.5 rounded-xl bg-amber-50 border border-amber-200 text-amber-900 text-xs flex items-start gap-2.5">
          <AlertTriangle className="w-4 h-4 text-amber-600 shrink-0 mt-0.5" />
          <div>
            <span className="font-bold">Cloudflare R2 not configured on this backend:</span>{' '}
            Set <code className="font-mono bg-amber-100 px-1 rounded">R2_ACCOUNT_ID</code>,{' '}
            <code className="font-mono bg-amber-100 px-1 rounded">R2_ACCESS_KEY_ID</code>,{' '}
            <code className="font-mono bg-amber-100 px-1 rounded">R2_SECRET_ACCESS_KEY</code>, and{' '}
            <code className="font-mono bg-amber-100 px-1 rounded">R2_BUCKET_NAME</code> on the backend to retrieve remote files.
          </div>
        </div>
      )}

      {/* Filter Bars */}
      <Card>
        <div className="space-y-3">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="text-[11px] font-bold uppercase tracking-wider text-slate-400 mr-2">Category:</span>
            {CATEGORY_FILTERS.map((f) => (
              <button
                key={f.id}
                onClick={() => setCategory(f.id)}
                className={`px-3 py-1.5 rounded-lg text-xs font-semibold transition-colors cursor-pointer ${
                  category === f.id
                    ? 'bg-blue-700 text-white shadow-xs'
                    : 'bg-slate-100 text-slate-600 hover:bg-slate-200'
                }`}
              >
                {f.label}
              </button>
            ))}
          </div>

          <div className="flex flex-wrap items-center gap-1.5 pt-2 border-t border-slate-100">
            <span className="text-[11px] font-bold uppercase tracking-wider text-slate-400 mr-2">Scenario:</span>
            {SCENARIO_FILTERS.map((f) => (
              <button
                key={f.id}
                onClick={() => setScenario(f.id)}
                className={`px-3 py-1 rounded-lg text-xs font-semibold transition-colors cursor-pointer ${
                  scenario === f.id
                    ? 'bg-indigo-700 text-white shadow-xs'
                    : 'bg-slate-100 text-slate-600 hover:bg-slate-200'
                }`}
              >
                {f.label}
              </button>
            ))}
          </div>
        </div>
      </Card>

      {listError && (
        <div className="p-4 rounded-xl bg-rose-50 border border-rose-200 text-rose-800 text-xs font-medium">
          {listError}
        </div>
      )}

      {loading ? (
        <div className="flex justify-center p-12"><Spinner /></div>
      ) : filteredDocs.length === 0 ? (
        <Empty title="No demo documents match this filter" hint="Select another category or scenario filter." />
      ) : (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          {filteredDocs.map((doc) => {
            const isBusy = activeDocId === doc.id;
            const liveRun = runs[doc.id];
            const summary = liveRun
              ? {
                  status: liveRun.status,
                  verification_outcome: liveRun.verification_outcome,
                  error_message: liveRun.error_message,
                }
              : doc.latest_run;
            const outcomeMeta = summary
              ? OUTCOME_STYLE[summary.verification_outcome] || OUTCOME_STYLE.pending
              : null;
            const err = docErrors[doc.id] || summary?.error_message;

            return (
              <div
                key={doc.id}
                className="glass-panel rounded-2xl p-5 bg-white border border-slate-200 flex flex-col justify-between gap-4"
              >
                <div className="space-y-2.5">
                  <div className="flex items-start justify-between gap-3">
                    <div className="flex items-center gap-2 flex-wrap">
                      <span className="font-mono text-[11px] font-bold text-blue-700 px-2 py-0.5 rounded bg-blue-50 border border-blue-200">
                        {doc.id}
                      </span>
                      <Pill tone="slate">{CATEGORY_LABEL[doc.category] || doc.category}</Pill>
                      <Pill
                        tone={
                          doc.scenario === 'valid'
                            ? 'emerald'
                            : doc.scenario === 'expired'
                            ? 'amber'
                            : 'rose'
                        }
                      >
                        {doc.scenario}
                      </Pill>
                    </div>
                    <span className="font-mono text-[11px] text-slate-500 shrink-0">
                      {fmtBytes(liveRun?.file_size ?? doc.file_size)}
                    </span>
                  </div>

                  <div>
                    <h3 className="font-bold text-slate-900 text-sm flex items-center gap-1.5">
                      <FileText className="w-4 h-4 text-slate-400 shrink-0" />
                      {doc.name}
                    </h3>
                    <p className="text-xs text-slate-600 mt-1 leading-relaxed">{doc.scenario_description}</p>
                  </div>

                  <div className="flex flex-wrap gap-2 text-[11px] text-slate-500 font-mono">
                    <span>Type: {doc.file_type}</span>
                    <span>•</span>
                    <span className="truncate max-w-xs" title={doc.object_key}>Key: {doc.object_key}</span>
                  </div>

                  {isBusy && (
                    <div className="p-2.5 rounded-xl bg-blue-50 border border-blue-200 text-xs text-blue-800 space-y-1.5">
                      <div className="flex items-center gap-2 font-semibold">
                        <Spinner className="w-3.5 h-3.5" />
                        <span>Retrieving from R2 &amp; running APH verification pipeline…</span>
                      </div>
                      <div className="w-full h-1.5 bg-blue-100 rounded-full overflow-hidden">
                        <div className="h-full bg-blue-600 w-2/3 animate-pulse rounded-full" />
                      </div>
                    </div>
                  )}

                  {!isBusy && summary && (
                    <div className="p-2.5 rounded-xl bg-slate-50 border border-slate-200 flex items-center justify-between gap-2 text-xs">
                      <div className="flex items-center gap-2">
                        <span className="text-slate-500 font-medium">Status:</span>
                        <span className="font-mono font-semibold text-slate-800 capitalize">{summary.status}</span>
                        {liveRun?.processing_progress != null && (
                          <span className="text-[11px] text-slate-500 font-mono">
                            ({liveRun.processing_progress}%)
                          </span>
                        )}
                      </div>
                      {outcomeMeta && (
                        <Pill tone={outcomeMeta.tone}>
                          {summary.verification_outcome === 'validated' && <CheckCircle2 className="w-3 h-3" />}
                          {summary.verification_outcome === 'manual_review' && <AlertTriangle className="w-3 h-3" />}
                          {(summary.verification_outcome === 'flagged' || summary.verification_outcome === 'failed') && (
                            <ShieldAlert className="w-3 h-3" />
                          )}
                          {outcomeMeta.label}
                        </Pill>
                      )}
                    </div>
                  )}

                  {err && (
                    <div className="p-2.5 rounded-xl bg-rose-50 border border-rose-200 text-xs text-rose-800 flex items-start gap-2">
                      <XCircle className="w-4 h-4 text-rose-600 shrink-0 mt-0.5" />
                      <span>{err}</span>
                    </div>
                  )}
                </div>

                <div className="flex flex-wrap items-center justify-between gap-2 pt-2 border-t border-slate-100">
                  <div className="flex items-center gap-2">
                    <Button
                      variant="primary"
                      busy={isBusy}
                      disabled={activeDocId !== null && !isBusy}
                      onClick={() => handleLoadAndVerify(doc)}
                    >
                      <Play className="w-3.5 h-3.5" /> Load for Verification
                    </Button>
                    {summary && summary.status !== 'failed' && (
                      <Button onClick={() => handleInspect(doc.id)}>
                        <Eye className="w-3.5 h-3.5" /> View Results
                      </Button>
                    )}
                  </div>
                  <button
                    onClick={() => handleDownload(doc)}
                    title="Get short-lived download link"
                    className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg text-xs font-semibold text-slate-600 hover:text-blue-700 hover:bg-blue-50 transition-colors cursor-pointer"
                  >
                    <Download className="w-3.5 h-3.5" /> Sample
                  </button>
                </div>
              </div>
            );
          })}
        </div>
      )}

      {inspectRun && (
        <Modal
          title={`${inspectRun.demo_document_id}: ${inspectRun.document_name}`}
          onClose={() => setInspectRun(null)}
        >
          <div className="space-y-4 text-xs">
            <div className="grid grid-cols-2 gap-2.5 p-3 rounded-xl bg-slate-50 border border-slate-200">
              <div>
                <p className="text-slate-400 font-semibold uppercase text-[10px]">Outcome</p>
                <p className="font-bold text-slate-900 mt-0.5 capitalize">{inspectRun.verification_outcome}</p>
              </div>
              <div>
                <p className="text-slate-400 font-semibold uppercase text-[10px]">Processing Stage</p>
                <p className="font-mono text-slate-800 mt-0.5">
                  {inspectRun.processing_stage || inspectRun.status} ({inspectRun.processing_progress ?? 100}%)
                </p>
              </div>
              <div>
                <p className="text-slate-400 font-semibold uppercase text-[10px]">Pages &amp; Object Key</p>
                <p className="font-mono text-slate-700 mt-0.5 truncate">
                  {inspectRun.total_pages ?? 1} page(s) · {inspectRun.object_key}
                </p>
              </div>
              <div>
                <p className="text-slate-400 font-semibold uppercase text-[10px]">Verified At</p>
                <p className="font-mono text-slate-700 mt-0.5">{fmtDate(inspectRun.uploaded_at)}</p>
              </div>
            </div>

            {!inspectRun.authorised_details_available ? (
              <div className="p-3 rounded-xl bg-blue-50 border border-blue-200 text-blue-900">
                <p className="font-semibold">Blind Institution Portal Protection Active</p>
                <p className="mt-1">
                  Detailed extracted fields, forensic indicators, and internal rule findings are visible only to authorised AICTE Scrutiny Officers.
                </p>
              </div>
            ) : (
              <>
                {inspectRun.findings && inspectRun.findings.length > 0 && (
                  <div>
                    <h4 className="font-bold text-slate-900 mb-1.5">
                      APH Rule &amp; Forensic Findings ({inspectRun.findings.length})
                    </h4>
                    <ul className="space-y-1.5 max-h-48 overflow-y-auto">
                      {inspectRun.findings.map((f) => (
                        <li key={f.id} className="p-2 rounded-lg bg-slate-50 border border-slate-200">
                          <div className="flex items-center justify-between gap-2">
                            <span className="font-semibold text-slate-800">{f.finding}</span>
                            <Pill tone={f.rag === 'red' ? 'rose' : f.rag === 'amber' ? 'amber' : 'emerald'}>
                              {f.rag.toUpperCase()}
                            </Pill>
                          </div>
                          {f.evidence && <p className="text-[11px] text-slate-500 mt-0.5">{f.evidence}</p>}
                        </li>
                      ))}
                    </ul>
                  </div>
                )}

                {inspectRun.verifications && inspectRun.verifications.length > 0 && (
                  <div>
                    <h4 className="font-bold text-slate-900 mb-1.5">Authority &amp; Signature Checks</h4>
                    <div className="space-y-1">
                      {inspectRun.verifications.map((v, idx) => (
                        <div key={idx} className="p-2 rounded-lg bg-slate-50 border border-slate-200 flex items-center justify-between gap-2">
                          <div>
                            <p className="font-semibold text-slate-800">{v.source_authority}</p>
                            {v.reason && <p className="text-[11px] text-slate-500">{v.reason}</p>}
                          </div>
                          <Pill tone={v.status === 'verified' ? 'emerald' : v.status === 'mismatch' || v.status === 'expired' ? 'rose' : 'amber'}>
                            {v.status}
                          </Pill>
                        </div>
                      ))}
                    </div>
                  </div>
                )}

                {inspectRun.pages && inspectRun.pages.length > 0 && (
                  <div>
                    <h4 className="font-bold text-slate-900 mb-1.5">
                      Extracted Information by Page ({inspectRun.total_pages ?? inspectRun.pages.length})
                    </h4>
                    <div className="space-y-1.5 max-h-48 overflow-y-auto">
                      {inspectRun.pages.map((pg) => {
                        const pageFields = Object.entries(pg.extracted_fields || {}).filter(
                          ([fk, fv]) => !fk.endsWith('_iso') && fk !== 'detected_dates' && fk !== 'pincodes' && fv !== null && fv !== undefined && typeof fv !== 'object',
                        );
                        return (
                          <div key={pg.page_number} className="p-2 rounded-lg bg-slate-50 border border-slate-200 space-y-1">
                            <div className="flex items-center justify-between gap-2">
                              <span className="font-semibold text-slate-800">Page {pg.page_number}</span>
                              <div className="flex items-center gap-1.5">
                                <Pill tone={pg.status === 'failed' ? 'rose' : pg.ocr_used ? 'amber' : 'slate'}>
                                  {pg.status === 'failed' ? 'Failed' : pg.ocr_used ? `OCR (${pg.engine})` : 'Native PDF'}
                                </Pill>
                                <span className="font-mono text-[10px] text-slate-400">{pg.char_count} ch</span>
                              </div>
                            </div>
                            {pageFields.length > 0 && (
                              <div className="flex flex-wrap gap-1">
                                {pageFields.map(([fk, fv]) => (
                                  <span key={fk} className="text-[10px] bg-white border border-slate-200 rounded px-1.5 py-0.5 text-slate-700">
                                    <span className="font-mono text-slate-400">{fk}:</span> {String(fv)}
                                  </span>
                                ))}
                              </div>
                            )}
                            {pg.extracted_text && (
                              <p className="text-[10px] font-mono text-slate-600 line-clamp-2">{pg.extracted_text}</p>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  </div>
                )}

                {inspectRun.extracted_fields && (
                  <div>
                    <h4 className="font-bold text-slate-900 mb-1.5">Extracted Metadata</h4>
                    <pre className="p-2.5 rounded-lg bg-slate-900 text-slate-100 text-[11px] font-mono overflow-x-auto max-h-44">
                      {JSON.stringify(inspectRun.extracted_fields, null, 2)}
                    </pre>
                  </div>
                )}
              </>
            )}
          </div>
        </Modal>
      )}
    </div>
  );
};
