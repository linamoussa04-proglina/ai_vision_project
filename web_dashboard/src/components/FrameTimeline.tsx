import { useEffect, useRef, useState } from 'react';
import { fetchFrameImage, USE_MOCK } from '../api/client';
import type { Frame } from '../types/api';

interface Props {
  frames: Frame[];
  loading?: boolean;
}

const PAGE_SIZE = 5;

export default function FrameTimeline({ frames, loading }: Props) {
  const [visibleCount, setVisibleCount] = useState(PAGE_SIZE);

  return (
    <section className="card frame-panel">
      <h2>Recent frames</h2>
      {loading ? <p className="muted">Loading frames...</p> : frames.length === 0 ? (
        <p className="muted">No saved frames for this session yet.</p>
      ) : (
        <>
          <div className="frame-gallery">
            {frames.slice(0, visibleCount).map((frame) => <FrameCard key={frame.id} frame={frame} />)}
          </div>
          {frames.length > PAGE_SIZE && (
            <div className="frame-gallery-actions">
              {visibleCount < frames.length && (
                <button type="button" className="button-secondary" onClick={() => setVisibleCount((count) => count + PAGE_SIZE)}>
                  Show more frames
                </button>
              )}
              {visibleCount > PAGE_SIZE && (
                <button type="button" className="button-secondary" onClick={() => setVisibleCount(PAGE_SIZE)}>
                  Show fewer frames
                </button>
              )}
            </div>
          )}
        </>
      )}
    </section>
  );
}

function FrameCard({ frame }: { frame: Frame }) {
  const captureTime = frame.captured_at
    ? new Date(frame.captured_at).toLocaleTimeString()
    : 'Unknown capture time';
  return (
    <figure className="frame-card">
      <ProtectedImage frame={frame} captureTime={captureTime} />
      <figcaption>
        <time dateTime={frame.captured_at ?? undefined}>{captureTime}</time>
        {frame.ocr_snippet && <p className="frame-ocr">{frame.ocr_snippet}</p>}
      </figcaption>
    </figure>
  );
}

function ProtectedImage({ frame, captureTime }: { frame: Frame; captureTime: string }) {
  const [url, setUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    let cancelled = false;
    let objectUrl: string | null = null;
    setUrl(null);
    setFailed(false);
    if (USE_MOCK) { setUrl(frame.image_url); return; }
    fetchFrameImage(frame.image_url).then((blob) => {
      if (cancelled) return;
      objectUrl = URL.createObjectURL(blob);
      setUrl(objectUrl);
    }).catch(() => { if (!cancelled) setFailed(true); });
    return () => { cancelled = true; if (objectUrl) URL.revokeObjectURL(objectUrl); };
  }, [frame.image_url]);

  if (!url || failed) {
    return <div className="frame-placeholder">{failed ? 'Image unavailable' : 'Loading image...'}</div>;
  }

  return (
    <>
      <button
        type="button"
        className="frame-preview-button"
        aria-label={`Open frame captured at ${captureTime}`}
        onClick={() => dialog.current?.showModal()}
      >
        <img src={url} alt="" loading="lazy" onError={() => setFailed(true)} />
      </button>
      <dialog ref={dialog} className="frame-dialog" aria-label={`Frame captured at ${captureTime}`}>
        <form method="dialog" className="frame-dialog-heading">
          <span>{captureTime}</span>
          <button type="submit" className="button-secondary">Close</button>
        </form>
        <img src={url} alt={`Camera frame captured at ${captureTime}`} loading="lazy" />
      </dialog>
    </>
  );
}
