import type { Session } from '../types/api';

interface Props {
  session: Session | null;
  loading?: boolean;
  onStop?: () => void;
  canStop?: boolean;
}

export default function SessionStatus({ session, loading, onStop, canStop }: Props) {
  if (loading) return <div className="card">Loading session status...</div>;
  if (!session) return <section className="card"><h2>Session details</h2><p className="muted">No active session. Details will appear when a session is available.</p></section>;

  const started = session.started_at ? new Date(session.started_at).toLocaleTimeString() : 'unavailable';
  const isActive = session.status === 'active';

  return (
    <div className="card">
      <h2>Session details</h2>
      <div className="row">
        <span className={`badge ${isActive ? 'badge-live' : 'badge-off'}`}>
          {isActive ? 'Session active' : 'Stopped'}
        </span>
        <span className="muted">Session {session.id}</span>
      </div>
      <p className="muted">Started at {started}</p>
      <p>{session.streaming_active == null ? 'Stream status unavailable' : session.streaming_active ? 'Camera publishing' : 'Camera offline'}</p>
      <p>{session.receiver_state === 'unavailable' ? 'Frame receiver unavailable' :
        session.last_frame_at && Date.now() - Date.parse(session.last_frame_at) < 10000
          ? `Frames arriving: ${session.saved_frame_count ?? 0} saved`
          : 'No recent saved frames'}</p>
      {isActive && canStop && onStop && (
        <button className="btn-danger" onClick={onStop}>
          Stop session
        </button>
      )}
    </div>
  );
}