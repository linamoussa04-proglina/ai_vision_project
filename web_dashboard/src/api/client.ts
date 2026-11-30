import { getMock } from './mock';

const BASE = import.meta.env.VITE_API_BASE_URL ?? 'http://localhost:8000';
export const USE_MOCK = (import.meta.env.VITE_USE_MOCK ?? 'false') === 'true';

export class ApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

let accessToken: string | null = sessionStorage.getItem('vision_access_token');
let onUnauthorized: (() => void) | null = null;
export function setUnauthorizedHandler(handler: (() => void) | null) { onUnauthorized = handler; }
function expired(status: number) { if (status === 401 && accessToken) onUnauthorized?.(); }
export interface LoginResult { access_token: string; token_type: string; user_id: string; role: string; }
export async function login(username: string, password: string): Promise<LoginResult> {
  const res = await fetch(`${BASE}/api/dashboard/login`, { method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: new URLSearchParams({ username, password }) });
  if (!res.ok) {
    const message = res.status === 401 ? 'Invalid username or password'
      : res.status === 403 ? 'The family dashboard is for family member accounts. Use the mobile app with a camera account.'
      : 'Sign-in failed';
    throw new ApiError(message, res.status);
  }
  return res.json();
}
// Existing auth integration calls this with the signed-in user's backend token.
export function setAccessToken(token: string | null) {
  accessToken = token;
  if (token) sessionStorage.setItem('vision_access_token', token);
  else sessionStorage.removeItem('vision_access_token');
}
export function hasSession() { return accessToken !== null; }
export function errorDetail(detail: unknown): string {
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) return detail.map(e => `${e.loc?.at(-1) ?? 'Input'}: ${e.msg}`).join('; ');
  return 'Request failed. Please retry.';
}
function authHeaders(): Record<string, string> {
  return accessToken ? { Authorization: `Bearer ${accessToken}` } : {};
}
export async function fetchFrameImage(path: string): Promise<Blob> {
  const url = new URL(path, BASE);
  if (url.origin !== new URL(BASE).origin) throw new Error('Unexpected media origin');
  const res = await fetch(url, { headers: authHeaders() });
  if (!res.ok) { expired(res.status); throw new ApiError('Image unavailable', res.status); }
  return res.blob();
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${BASE}${path}`, {
    ...init,
    headers: {
      'Content-Type': 'application/json',
      ...authHeaders(),
      ...(init?.headers ?? {}),
    },
  });
  if (!res.ok) {
    expired(res.status);
    let detail = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      detail = errorDetail(body?.detail ?? detail);
    } catch { }
    throw new ApiError(detail, res.status);
  }
  if (res.status === 204) return undefined as T;
  return res.json() as Promise<T>;
}

export const api = {
  get: <T>(path: string) => request<T>(path),
  post: <T>(path: string, body: unknown) =>
    request<T>(path, { method: 'POST', body: JSON.stringify(body) }),
};

export { getMock };
