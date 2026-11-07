import type { LinkedUser } from '../types/api';

interface Props {
  loading?: boolean;
  users: LinkedUser[];
  selectedId: string | null;
  onSelect: (id: string) => void;
}

export default function LinkedUserSelector({ users, selectedId, onSelect, loading }: Props) {
  return (
    <div className="card">
      <h2>Camera users</h2><p className="muted selector-intro">Select a person to view their session.</p>
      {loading ? <p className="empty-state" role="status">Loading authorized users...</p> : users.length === 0 ? (
        <p className="muted">No authorized users yet. Request access in Family sharing below.</p>
      ) : (
        <ul className="user-list">
          {users.map((u) => (
            <li key={u.id}>
              <button
                className={`user-btn ${selectedId === u.id ? 'selected' : ''}`}
                onClick={() => onSelect(u.id)}
                aria-pressed={selectedId === u.id}
              >
                <span className="user-name">{u.display_name}<small>{selectedId === u.id ? 'Selected camera user' : 'Authorized camera user'}</small></span>
                <span className="selection-indicator" aria-hidden="true">{selectedId === u.id ? 'Selected' : 'View'}</span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}