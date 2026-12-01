import type { Session } from '../types/api';

interface Props {
  session: Session | null;
  loading?: boolean;
  onStop?: () => void;
  canStop?: boolean;
}

const receiverMessages: Record<NonNullable<Session['receiver_state']>, string> = {
  unavailable: 'Current camera receiver status is unavailable.',
  waiting: 'Waiting for video from the camera.',
  receiving: 'Camera video is reaching the frame receiver.',
  disconnected: 'The camera track or receiver connection ended.',
  error: 'The frame receiver encountered an error. It will retry while capture is eligible.',
  stopped: 'Frame capture has stopped.',
  expired: 'Frame capture reached its session time limit.',
};

const rejectionMessages: Record<NonNullable<Session['last_frame_rejection']>, string> = {
  blurry: 'The last skipped sample was too blurry.',
  near_duplicate: 'The last skipped sample was too similar to an earlier frame.',
  invalid_image: 'The last skipped sample could not be decoded or processed.',
  redaction_failed: 'The last skipped sample could not be safely redacted.',
};

export default function SessionStatus({ session, loading, onStop, canStop }: Props) {
  if (loading) return <div className="card">Loading session status...</div>;
  if (!session) return <section className="card"><h2>Session details</h2><p className="muted">No active session. Details will appear when a session is available.</p></section>;

  const started = session.started_at ? new Date(session.started_at).toLocaleTimeString() : 'unavailable';
  const isActive = session.status === 'active';
  const receiverState = isActive ? session.receiver_state ?? 'unavailable' : 'stopped';
  const streaming = isActive && session.streaming_active === true;
  const frameCount = session.saved_frame_count;
  const lastSaved = session.last_frame_at;

  return (
    <div className="card">
      <h2>Session details</h2>
      <div className="row">
        <span className="badge badge-off">
          {isActive ? 'Session open' : 'Session stopped'}
        </span>
        <span className="muted">Session {session.id}</span>
      </div>
      <p className="muted">Started at {started}</p>
      <p>{receiverMessages[receiverState]}</p>
      {session.last_received_at && (
        <p>Last camera frame received at <time dateTime={session.last_received_at}>{new Date(session.last_received_at).toLocaleTimeString()}</time></p>
      )}
      {frameCount === 0 && <p>No saved frames are currently available.</p>}
      {frameCount != null && frameCount > 0 && (
        <p>{frameCount} saved {frameCount === 1 ? 'frame' : 'frames'} available
          {lastSaved && <>. Latest capture at <time dateTime={lastSaved}>{new Date(lastSaved).toLocaleTimeString()}</time></>}
        </p>
      )}
      {streaming && session.last_frame_rejection && <p>{rejectionMessages[session.last_frame_rejection]}</p>}
      {isActive && canStop && onStop && (
        <button className="btn-danger" onClick={onStop}>
          Stop session
        </button>
      )}
    </div>
  );
}
