import { useEffect, useState } from 'react';
import { fetchFrameImage, USE_MOCK } from '../api/client';
import type { Frame } from '../types/api';

interface Props {
  frames: Frame[];
  loading?: boolean;
}

export default function FrameTimeline({ frames, loading }: Props) {
  if (loading) return <div className="card">Loading frames...</div>;
  if (frames.length === 0) return <section className="card"><h2>Recent frames</h2><p className="muted">No saved frames for this session yet.</p></section>;

  return (
    <div className="card">
      <h2>Recent frames</h2>
      <div className="timeline">
        {frames.map((f) => (
          <figure key={f.id} className={`frame ${f.is_key_frame ? 'key' : ''}`}>
            <ProtectedImage frame={f} />
            <figcaption>
              <div className="time">{new Date(f.captured_at).toLocaleTimeString()}</div>
              {f.ocr_snippet && <div className="ocr">{f.ocr_snippet}</div>}
              {f.quality_score != null && <div className="quality">q {f.quality_score.toFixed(2)}</div>}
            </figcaption>
          </figure>
        ))}
      </div>
    </div>
  );
}
function ProtectedImage({ frame }: { frame: Frame }) {
  const [url, setUrl] = useState<string | null>(null);
  useEffect(() => {
    let cancelled = false;
    let objectUrl: string | null = null;
    setUrl(null);
    if (USE_MOCK) { setUrl(frame.image_url); return; }
    fetchFrameImage(frame.image_url).then(blob => {
      if (cancelled) return;
      objectUrl = URL.createObjectURL(blob);
      setUrl(objectUrl);
    }).catch(() => { if (!cancelled) setUrl(null); });
    return () => { cancelled = true; if (objectUrl) URL.revokeObjectURL(objectUrl); };
  }, [frame.image_url]);
  return url ? <img src={url} alt="Sampled frame" loading="lazy" /> : <span>Image unavailable</span>;
}
