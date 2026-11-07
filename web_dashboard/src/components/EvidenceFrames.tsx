import type { EvidenceFrame } from '../types/api';

export default function EvidenceFrames({ evidence }: { evidence: EvidenceFrame[] }) {
  if (evidence.length === 0) return null;
  return (
    <div className="evidence">
      {evidence.map((e) => (
        <div key={e.frame_id} className="ev-item">
          {e.image_url && <img src={e.image_url} alt="evidence frame" loading="lazy" />}
          <small>{e.ocr_snippet ?? e.frame_id}</small>
        </div>
      ))}
    </div>
  );
}