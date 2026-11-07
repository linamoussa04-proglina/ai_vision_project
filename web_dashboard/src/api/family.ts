import { api, USE_MOCK, getMock } from './client';
import type { LinkedUser, Session, ViewerToken } from '../types/api';

/**
 * Fetch the list of linked users (family members).
 * In a real app, this is derived from the `family_links` table in PostgreSQL.
 */
export async function fetchLinkedUsers(): Promise<LinkedUser[]> {
  if (USE_MOCK) {
    return getMock.linkedUsers();
  }
  
  return api.get<LinkedUser[]>('/api/me/linked-users');
}

/**
 * Fetch the active session for a specific user.
 * If the user has no active session, the backend returns a 404.
 */
export async function fetchActiveSession(userId: string): Promise<Session | null> {
  if (USE_MOCK) {
    return getMock.activeSession(userId);
  }

  try {
    return await api.get<Session>(`/api/users/${encodeURIComponent(userId)}/active-session`);
  } catch (e: any) {
    // If 404, it means no active session exists (which is normal)
    if (e?.status === 404) return null;
    throw e;
  }
}

/**
 * Request a short-lived subscribe-only token to view the live stream.
 */
export async function fetchViewerToken(sessionId: string): Promise<ViewerToken> {
  if (USE_MOCK) {
    return getMock.viewerToken(sessionId);
  }

  // Calls the exact endpoint we created in FastAPI: /api/sessions/{session_id}/viewer-token
  return await api.post<ViewerToken>(
    `/api/sessions/${encodeURIComponent(sessionId)}/viewer-token`,
    {}
  );
}