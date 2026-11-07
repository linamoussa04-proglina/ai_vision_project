import { useEffect, useRef, useState } from 'react';
import { Room, RoomEvent, Track } from 'livekit-client';
import type { ViewerToken } from '../types/api';

interface Props {
  emptyMessage?: string;
  token: ViewerToken | null;
  mockMode?: boolean;
}

export default function LiveKitVideo({ token, mockMode, emptyMessage }: Props) {
  const videoRef = useRef<HTMLVideoElement>(null);
  const roomRef = useRef<Room | null>(null);
  const [state, setState] = useState<'idle' | 'connecting' | 'waiting' | 'live' | 'error'>('idle');
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!token) {
      setState('idle');
      return;
    }

    if (mockMode) {
      setState('live');
      return;
    }

    let cancelled = false;
    const room = new Room();
    roomRef.current = room;
    setState('connecting');
    setError(null);

    room.on(RoomEvent.TrackSubscribed, (track) => {
      if (!cancelled && track.kind === Track.Kind.Video && videoRef.current) {
        track.attach(videoRef.current);
        setState('live');
      }
    });

    room.on(RoomEvent.TrackUnsubscribed, track => {
      track.detach();
      if (!cancelled && track.kind === Track.Kind.Video) setState('waiting');
    });
    room.on(RoomEvent.TrackMuted, publication => {
      if (!cancelled && publication.kind === Track.Kind.Video) setState('waiting');
    });
    room.on(RoomEvent.TrackUnmuted, publication => {
      if (!cancelled && publication.kind === Track.Kind.Video && publication.track) setState('live');
    });
    room.on(RoomEvent.Reconnecting, () => { if (!cancelled) setState('connecting'); });
    room.on(RoomEvent.Reconnected, () => {
      if (!cancelled) setState(videoRef.current?.srcObject ? 'live' : 'waiting');
    });
    room.on(RoomEvent.Disconnected, () => { if (!cancelled) setState('idle'); });

    room
      .connect(token.url, token.token)
      .then(() => {
        if (cancelled) { void room.disconnect(); return; }
        setState(current => current === 'live' ? current : 'waiting');
      })
      .catch((e) => {
        if (cancelled) return;
        void room.disconnect();
        setError(String(e?.message ?? e));
        setState('error');
      });

    return () => {
      cancelled = true;
      room.remoteParticipants.forEach(participant => participant.trackPublications.forEach(publication => publication.track?.detach()));
      if (videoRef.current) videoRef.current.srcObject = null;
      void room.disconnect();
      roomRef.current = null;
    };
  }, [token, mockMode]);

  if (!token) {
    return (
      <div className="video-wrap">
        <div className="video-placeholder" role="status"><span className="camera-symbol" aria-hidden="true" /><strong>Camera standing by</strong><p>{emptyMessage ?? 'Select an authorized user with an active session.'}</p></div>
      </div>
    );
  }

  return (
    <div className="video-wrap">
      {mockMode ? (
        <div className="video-placeholder live">
          <span className="pulse-dot" /> Mock live stream (LiveKit disabled)
        </div>
      ) : (
        <video ref={videoRef} autoPlay playsInline muted className="video" aria-label="Live camera stream" />
      )}
      {!mockMode && state !== 'live' && <div className="video-overlay" role="status"><strong>{state === 'connecting' ? 'Connecting to camera...' : state === 'waiting' ? 'Connected - Waiting for video' : state === 'error' ? 'Unable to connect' : 'Stream disconnected'}</strong><p>{state === 'error' ? error : 'Video will appear when the camera is available.'}</p></div>}
      <div className={`video-status ${state}`} role="status">
        {state === 'connecting' && 'Connecting...'}
        {state === 'live' && (mockMode ? 'MOCK' : 'LIVE')}
        {state === 'waiting' && 'Waiting for camera video'}
        {state === 'idle' && 'Disconnected'}
        {state === 'error' && `Error: ${error}`}
      </div>
    </div>
  );
}
