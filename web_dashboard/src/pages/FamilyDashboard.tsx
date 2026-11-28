import { useEffect, useMemo, useState } from 'react';
import {
  fetchActiveSession,
  fetchLinkedUsers,
  fetchViewerToken,
} from '../api/family';
import { USE_MOCK } from '../api/client';
import { fetchFrames, fetchSessionStatus } from '../api/sessions';
import type {
  Frame,
  LinkedUser,
  Session,
  ViewerToken,
} from '../types/api';
import LinkedUserSelector from '../components/LinkedUserSelector';
import LiveKitVideo from '../components/LiveKitVideo';
import SessionStatus from '../components/SessionStatus';
import FrameTimeline from '../components/FrameTimeline';
import QuestionHistory from '../components/QuestionHistory';

export default function FamilyDashboard() {
  const [users, setUsers] = useState<LinkedUser[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [session, setSession] = useState<Session | null>(null);
  const [viewerToken, setViewerToken] = useState<ViewerToken | null>(null);
  const [frames, setFrames] = useState<Frame[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  // 1. Fetch linked users
  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    fetchLinkedUsers()
      .then((u) => {
        if (cancelled) return;
        setUsers(u);
        if (u.length > 0) setSelectedId(u[0].id);
      })
      .catch((e) => setError(String(e?.message ?? e)))
      .finally(() => setLoading(false));
    return () => {
      cancelled = true;
    };
  }, []);

  // Poll authorization and active-session discovery, including when initially offline.
  useEffect(() => {
    if (!selectedId) return;
    let cancelled = false;
    let polling = false;
    let roomSession: string | null = null;
    setSession(null); setViewerToken(null); setFrames([]); setError(null);
    const refresh = async () => {
      if (polling) return;
      polling = true;
      try {
        const active = await fetchActiveSession(selectedId);
        if (cancelled) return;
        if (!active) {
          roomSession = null; setSession(null); setViewerToken(null); setFrames([]); return;
        }
        const status = await fetchSessionStatus(active.id);
        if (cancelled) return;
        if (roomSession !== active.id) setFrames([]);
        setSession(status);
        if (status.status !== 'active') { roomSession = null; setViewerToken(null); return; }
        if (roomSession !== active.id) {
          const token = await fetchViewerToken(active.id);
          if (cancelled) return;
          if (active.livekit_room_name && token.room_name !== active.livekit_room_name) throw new Error('Viewer room mismatch');
          setViewerToken(token); roomSession = active.id;
        }
        const recent = await fetchFrames(active.id);
        if (!cancelled) { setFrames(recent); setError(null); }
      } catch (e) {
        if (!cancelled) {
          roomSession = null; setViewerToken(null); setSession(null); setFrames([]);
          setError(`Session unavailable: ${String(e)}`);
        }
      } finally { polling = false; }
    };
    void refresh();
    const timer = window.setInterval(refresh, 3000);
    return () => { cancelled = true; window.clearInterval(timer); };
  }, [selectedId]);

  const selectedUser = useMemo(
    () => users.find((u) => u.id === selectedId) ?? null,
    [users, selectedId],
  );

  return (
    <main className="dashboard" id="dashboard-main" tabIndex={-1}>
      <header className="topbar">
        <div>
          <p className="eyebrow">Your family, in view</p><h1>Live overview</h1>
          <p className="muted">
            {selectedUser ? `View ${selectedUser.display_name}: camera and session activity.` : 'Choose an authorized camera user to view their stream.'}
            {USE_MOCK && ' | Preview mode'}
          </p>
        </div>
      </header>

      {error && <div className="error-banner" role="alert">{error}</div>}

      <div className="grid">
        <aside>
          <LinkedUserSelector
            loading={loading}
            users={users}
            selectedId={selectedId}
            onSelect={setSelectedId}
          />
        </aside>

        <section className="main-col">
          <section className="stream-panel" aria-labelledby="stream-heading"><div className="stream-heading"><div><p className="eyebrow">Camera view</p><h2 id="stream-heading">{selectedUser?.display_name ?? 'Live stream'}</h2></div><span className="muted">Authorized viewing only</span></div><LiveKitVideo token={viewerToken} mockMode={USE_MOCK} emptyMessage={loading ? 'Loading authorized users...' : error ? 'Session unavailable. See the message above.' : !selectedUser ? 'Choose an authorized camera user to get started.' : session?.status === 'active' ? 'Preparing your viewing connection...' : 'No live video available. Waiting for an active camera session.'} /></section>
          <SessionStatus session={session} loading={loading} />
          <div className="activity-grid">
            <QuestionHistory
              key={`${selectedId}:${session?.id}`}
              sessionId={session?.status === 'active' && session.user_id === selectedId ? session.id : null}
            />
            <FrameTimeline
              key={`frames:${selectedId}:${session?.id}`}
              frames={session?.user_id === selectedId ? frames : []}
            />
          </div>
        </section>
      </div>
    </main>
  );
}
