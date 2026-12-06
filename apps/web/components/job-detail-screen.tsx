"use client";

import { ImageJob, isTerminalStatus } from "@image-platform/shared";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { startTransition, useEffect, useRef, useState } from "react";

import { fetchImageJob, imageResultUrl, retryImageJob } from "@/lib/api";

function formatDate(value: string | null) {
  if (!value) return "-";
  return new Intl.DateTimeFormat(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
  }).format(new Date(value));
}

export function JobDetailScreen({ jobId }: { jobId: string }) {
  // Route changes retire the previous job's state and pending reads together.
  return <JobDetail key={jobId} jobId={jobId} />;
}

function JobDetail({ jobId }: { jobId: string }) {
  const router = useRouter();
  const [job, setJob] = useState<ImageJob | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [isRetrying, setIsRetrying] = useState<"same" | "new" | null>(null);
  const refreshJob = useRef<() => void>(() => {});
  const retryLifetime = useRef<object | null>(null);

  useEffect(() => {
    const lifetime = {};
    retryLifetime.current = lifetime;
    let active = true;
    let pending = false;
    let terminal = false;
    let timer: number | undefined;

    async function refresh() {
      if (!active || pending) return;
      pending = true;
      window.clearTimeout(timer);
      try {
        const response = await fetchImageJob(jobId);
        if (!active) return;
        terminal = isTerminalStatus(response.status);
        setJob(response);
        setError(null);
      } catch (refreshError) {
        if (!active) return;
        setError(refreshError instanceof Error ? refreshError.message : "Unable to load job details.");
      } finally {
        pending = false;
        // Wait until this read settles before allowing the next automatic poll.
        if (active && !terminal) {
          timer = window.setTimeout(() => void refresh(), 3000);
        }
      }
    }

    refreshJob.current = () => void refresh();
    void refresh();
    return () => {
      active = false;
      retryLifetime.current = null;
      window.clearTimeout(timer);
      refreshJob.current = () => {};
    };
  }, [jobId]);

  async function triggerRetry(seedStrategy: "same" | "new") {
    const lifetime = retryLifetime.current;
    if (!lifetime) return;
    setIsRetrying(seedStrategy);
    try {
      const nextJob = await retryImageJob(jobId, { seed_strategy: seedStrategy });
      if (retryLifetime.current !== lifetime) return;
      startTransition(() => router.push(`/images/${nextJob.id}`));
    } catch (retryError) {
      if (retryLifetime.current !== lifetime) return;
      setError(retryError instanceof Error ? retryError.message : "Unable to retry the job.");
    } finally {
      if (retryLifetime.current === lifetime) setIsRetrying(null);
    }
  }

  return (
    <main className="shell">
      <div className="shell__inner detail-panel panel">
        <div className="section-title detail-header">
          <div>
            <div className="hero__eyebrow">Job detail</div>
            <h1>{job?.prompt_original ?? "Loading job..."}</h1>
            <p className="section-subtitle">Track progress, download the result, or retry with the same or a fresh seed.</p>
          </div>
          <Link href="/" className="button button--secondary">
            Back to queue
          </Link>
        </div>

        {error ? <div className="error">{error}</div> : null}

        {!job ? (
          <div className="muted">Loading job...</div>
        ) : (
          <div className="detail-layout">
            <div className="detail-meta">
              <div className="detail-image">
                {job.status === "succeeded" ? (
                  <img src={imageResultUrl(job.id)} alt={job.prompt_original} />
                ) : (
                  <div style={{ padding: 24 }}>
                    <div className="badge" data-status={job.status}>
                      {job.status}
                    </div>
                    <div style={{ marginTop: 16 }} className="progress">
                      <span style={{ width: `${job.progress_percent}%` }} />
                    </div>
                    <p className="muted">{job.progress_stage}</p>
                  </div>
                )}
              </div>

              <div className="toolbar">
                <button className="button button--secondary" type="button" onClick={() => refreshJob.current()}>
                  Refresh
                </button>
                <button className="button button--secondary" type="button" disabled={Boolean(isRetrying)} onClick={() => void triggerRetry("same")}>
                  {isRetrying === "same" ? "Retrying..." : "Retry same seed"}
                </button>
                <button className="button button--secondary" type="button" disabled={Boolean(isRetrying)} onClick={() => void triggerRetry("new")}>
                  {isRetrying === "new" ? "Retrying..." : "Retry new seed"}
                </button>
                {job.status === "succeeded" ? (
                  <a className="button" href={imageResultUrl(job.id)} download>
                    Download image
                  </a>
                ) : null}
              </div>

              {job.error_message ? <div className="error">{job.error_message}</div> : null}
            </div>

            <div className="detail-meta">
              <div className="badge" data-status={job.status}>
                {job.status}
              </div>
              <div className="meta-grid">
                <div className="meta-card">
                  <div className="label">Mode</div>
                  <strong>{job.mode}</strong>
                </div>
                <div className="meta-card">
                  <div className="label">Aspect ratio</div>
                  <strong>{job.aspect_ratio}</strong>
                </div>
                <div className="meta-card">
                  <div className="label">Seed</div>
                  <strong className="mono">{job.seed}</strong>
                </div>
                <div className="meta-card">
                  <div className="label">Attempts</div>
                  <strong>{job.attempt_count} / {job.max_attempts}</strong>
                </div>
                <div className="meta-card">
                  <div className="label">Created</div>
                  <strong>{formatDate(job.created_at)}</strong>
                </div>
                <div className="meta-card">
                  <div className="label">Heartbeat</div>
                  <strong>{formatDate(job.heartbeat_at)}</strong>
                </div>
              </div>

              <div className="meta-card">
                <div className="label">Prompt used</div>
                <strong>{job.prompt_final}</strong>
              </div>

              <div className="meta-card">
                <div className="label">Negative prompt</div>
                <strong>{job.negative_prompt || "-"}</strong>
              </div>

              <div className="meta-card">
                <div className="label">Generation params</div>
                <pre className="mono" style={{ whiteSpace: "pre-wrap", margin: 0 }}>{JSON.stringify(job.generation_params, null, 2)}</pre>
              </div>
            </div>
          </div>
        )}
      </div>
    </main>
  );
}
