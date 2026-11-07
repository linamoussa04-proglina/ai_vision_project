import { useEffect, useState } from 'react';
import FamilyDashboard from './pages/FamilyDashboard';
import { api, login, setAccessToken, setUnauthorizedHandler, hasSession, USE_MOCK } from './api/client';

interface Link { id: string; camera_username: string; family_username: string; status: string; }
export default function App() {
  const [user, setUser] = useState<{role: string; name: string} | null>(null);
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [camera, setCamera] = useState('');
  const [links, setLinks] = useState<Link[]>([]);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [restoring, setRestoring] = useState(!USE_MOCK && hasSession());
  const [registering, setRegistering] = useState(false);
  const [role, setRole] = useState('family_member');
  const [notice, setNotice] = useState('');
  const [revision, setRevision] = useState(0);
  const clear = () => { setAccessToken(null); setUser(null); setLinks([]); setPassword(''); };
  useEffect(() => {
    setUnauthorizedHandler(() => { clear(); setError('Your session expired. Sign in again.'); });
    if (!USE_MOCK && hasSession()) {
      void api.get<{role: string; username: string}>('/api/me')
        .then(me => setUser({role: me.role, name: me.username}))
        .catch(e => setError(String(e)))
        .finally(() => setRestoring(false));
    }
    return () => setUnauthorizedHandler(null);
  }, []);
  async function refresh() { if (!USE_MOCK) setLinks(await api.get<Link[]>('/api/family-links')); }
  useEffect(() => {
    if (!user || USE_MOCK) return;
    let cancelled = false;
    const load = () => api.get<Link[]>('/api/family-links').then(result => { if (!cancelled) setLinks(result); }).catch(e => { if (!cancelled) setError(String(e)); });
    void load();
    const timer = window.setInterval(load, 3000);
    return () => { cancelled = true; window.clearInterval(timer); };
  }, [user]);
  async function action(path: string, body: unknown = {}) {
    setBusy(true); setError('');
    try { await api.post(path, body); await refresh(); setRevision(v => v + 1); }
    catch (e) { setError(String(e)); await refresh().catch(() => {}); }
    finally { setBusy(false); }
  }
  if (restoring) return <main className="card login-card" role="status">Restoring your session...</main>;
  if (!user) return <main className="card login-card">
    <p className="eyebrow">AI Vision Assistant</p><h1>{registering ? 'Create your account' : 'Welcome back'}</h1><p className="muted login-intro">Sign in to view the people who share their camera with you.</p>
    {USE_MOCK && <p>Preview mode: no real video or authorization test</p>}
    <form onSubmit={async event => {
      event.preventDefault(); setBusy(true); setError('');
      try {
        if (registering) {
          if (USE_MOCK) throw new Error('Registration requires the real backend. Disable preview mode.');
          if (!/^[a-zA-Z0-9_.-]{1,80}$/.test(username.trim())) throw new Error('Username: use 1-80 letters, numbers, dots, underscores or hyphens.');
          if ([...password].length < 8 || new TextEncoder().encode(password).length > 72) throw new Error('Password: at least 8 characters and at most 72 UTF-8 bytes.');
          await api.post('/api/register', {username: username.trim(), password, role});
          setRegistering(false); setPassword('');
          setNotice('Account created. Sign in to continue. Family access requires camera-user approval.');
          return;
        }
        if (USE_MOCK) setUser({role: 'family_member', name: 'Mock viewer'});
        else { const result = await login(username.trim(), password); setAccessToken(result.access_token); setUser({role: result.role, name: username}); }
        setPassword('');
      } catch (e) { setError(String(e)); } finally { setBusy(false); }
    }}>
      <label>Username <input value={username} autoComplete="username" onChange={e => setUsername(e.target.value)} required={!USE_MOCK}/></label>
      <label>Password <input type="password" value={password} autoComplete={registering ? 'new-password' : 'current-password'} onChange={e => setPassword(e.target.value)} required={!USE_MOCK}/></label>
      {registering && <>
        <label>Account type <select value={role} onChange={e => setRole(e.target.value)}>
          <option value="family_member">Family member</option><option value="camera_user">Camera user</option>
        </select></label>
        <p className="muted">Username: 1-80 letters, numbers, dots, underscores or hyphens. Password: at least 8 characters, at most 72 UTF-8 bytes. Sharing requires approval.</p>
      </>}
      <button disabled={busy}>{registering ? (busy ? 'Creating account...' : 'Create account') : busy ? 'Signing in...' : USE_MOCK ? 'Open mock dashboard' : 'Sign in'}</button>
    </form>
    <button className="button-secondary" disabled={busy} onClick={() => { setRegistering(!registering); setError(''); setNotice(''); }}>{registering ? 'Back to sign in' : 'Create an account'}</button>
    {notice && <p role="status">{notice}</p>}
    {error && <p role="alert" className="error-banner">{error}</p>}
  </main>;
  return <div className="app-shell">
    <a className="skip-link" href="#dashboard-main">Skip to dashboard</a>
    <header className="app-header"><div className="brand"><span className="brand-mark" aria-hidden="true">V</span><div><strong>AI Vision Assistant</strong><span className="muted">Family dashboard</span></div></div><div className="account"><span><strong>{user.name}</strong><small>{user.role === 'family_member' ? 'Family member' : 'Camera user'}{USE_MOCK && ' | Preview mode'}</small></span>
      <button onClick={() => {
        const pending = USE_MOCK ? Promise.resolve() : api.post('/api/logout', {});
        clear();
        void pending.catch(() => setError('Signed out locally; server disconnect could not be confirmed.'));
      }} className="button-secondary">Sign out</button></div>
    </header>
    {error && <p role="alert" className="error-banner">{error}</p>}
    <FamilyDashboard key={revision}/>
    {!USE_MOCK && <section className="card sharing-panel" aria-labelledby="sharing-heading">
      <div className="section-heading"><div><p className="eyebrow">Access &amp; permissions</p><h2 id="sharing-heading">Family sharing</h2><p className="muted">Camera users choose who can view their sessions. Requests require their approval.</p></div><button className="button-secondary" onClick={() => { void refresh(); setRevision(v => v + 1); }}>Refresh status</button></div>
      {user.role === 'family_member' && <form className="sharing-form" onSubmit={e => { e.preventDefault(); void action('/api/family-links', {camera_username: camera}); }}>
        <label>Camera username <input value={camera} onChange={e => setCamera(e.target.value)} required/></label>
        <button disabled={busy}>Request access</button>
      </form>}
      {links.length === 0 && <p className="empty-state">No sharing requests yet. Approved camera users will appear in your dashboard.</p>}
      <ul className="sharing-list">{links.map(link => <li key={link.id}><div><strong>{link.camera_username}</strong><span className="muted">Sharing with {link.family_username}</span></div><span className={`badge ${link.status === 'approved' ? 'badge-live' : 'badge-off'}`}>{link.status.replaceAll('_', ' ')}</span>
        {user.role === 'camera_user' && <>
          <button disabled={busy || link.status === 'approved'} onClick={() => void action(`/api/family-links/${link.id}/approve`)}>Approve sharing</button>
          <button disabled={busy} onClick={() => void action(`/api/family-links/${link.id}/revoke`)}>Revoke / retry disconnect</button>
        </>}
      </li>)}</ul>
    </section>}
  </div>;
}
