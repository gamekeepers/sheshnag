'use client';

import { useState, useEffect, useCallback } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';

const BACKEND = process.env.NEXT_PUBLIC_BACKEND_URL || 'http://localhost:8000';

const INK = '#16182d';
const MUTED = '#5c5f73';
const PAPER = '#faf8f5';
const LINE = 'rgba(22,24,45,0.12)';

const buttonStyle = (primary) => ({
  padding: '10px 18px', borderRadius: 999, border: `1px solid ${INK}`,
  background: primary ? INK : '#fff', color: primary ? PAPER : INK,
  fontSize: 14, fontWeight: 500, cursor: 'pointer',
});

function headers() {
  return {
    'Authorization': `Bearer ${localStorage.getItem('mk_token')}`,
    ...(process.env.NEXT_PUBLIC_NGROK_ENABLED === 'true' && { 'ngrok-skip-browser-warning': 'true' }),
  };
}

const UNREACHABLE = 'Cannot reach server. Please try again.';

// Invites still open to this user, or null when there is no usable session.
async function fetchInvites() {
  const res = await fetch(`${BACKEND}/v1/me/invites`, { headers: headers() });
  if (res.status === 401 || res.status === 403) return null;
  if (!res.ok) throw new Error();
  const { data } = await res.json();
  return data.filter(i => !i.accepted && !i.expired);
}

/**
 * Where an invite email lands (`/join?token=…`), and where a signed-in user
 * sees every invite waiting for them. Without a token it lists them all.
 */
export default function JoinPage() {
  const router = useRouter();
  const [signedIn, setSignedIn] = useState(null); // null until checked
  const [token, setToken] = useState('');
  const [invites, setInvites] = useState(null);
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);

  const show = useCallback((list) => {
    setSignedIn(list !== null);
    setInvites(list || []);
  }, []);

  useEffect(() => {
    const t = new URLSearchParams(window.location.search).get('token') || '';
    // completeLogin() brings the invitee back here after sign-in or sign-up.
    if (t) sessionStorage.setItem('mk_next', `/join?token=${encodeURIComponent(t)}`);
    fetchInvites()
      .then(list => { setToken(t); show(list); })
      .catch(() => setMessage(UNREACHABLE));
  }, [show]);

  async function respond(invite, accept) {
    setBusy(true);
    setMessage('');
    try {
      const path = `/v1/orgs/join/${encodeURIComponent(invite.token)}${accept ? '' : '/decline'}`;
      const res = await fetch(`${BACKEND}${path}`, { method: 'POST', headers: headers() });
      const body = await res.json();
      if (!res.ok) {
        setMessage(body.detail || 'Something went wrong. Please try again.');
      } else {
        sessionStorage.removeItem('mk_next');
        setMessage(accept ? `You joined ${invite.org_name}.` : `Invite to ${invite.org_name} declined.`);
      }
      show(await fetchInvites());
    } catch {
      setMessage(UNREACHABLE);
    } finally {
      setBusy(false);
    }
  }

  function switchAccount() {
    localStorage.removeItem('mk_token');
    localStorage.removeItem('mk_user');
    router.push('/login');
  }

  const shown = invites && token ? invites.filter(i => i.token === token) : invites;

  return (
    <div style={{ background: PAPER, minHeight: '100vh', display: 'flex', alignItems: 'center', justifyContent: 'center', padding: 24, color: INK, fontFamily: "'Geist', 'Inter', -apple-system, sans-serif" }}>
      <div style={{ width: '100%', maxWidth: 440, background: '#fff', border: `1px solid ${LINE}`, borderRadius: 20, padding: '36px 32px' }}>
        <h1 style={{ fontFamily: "Georgia, 'Times New Roman', serif", fontWeight: 400, fontSize: 30, margin: '0 0 20px' }}>
          Organization invites
        </h1>

        {message && <p role="status">{message}</p>}

        {signedIn === false && (
          <>
            <p style={{ color: MUTED }}>Sign in with the address that was invited. No account yet? Sign up first.</p>
            <div style={{ display: 'flex', gap: 10 }}>
              <Link href="/login" style={{ ...buttonStyle(true), textDecoration: 'none' }}>Sign in</Link>
              <Link href="/signup" style={{ ...buttonStyle(false), textDecoration: 'none' }}>Sign up</Link>
            </div>
          </>
        )}

        {signedIn && shown && (
          <>
            {shown.map(invite => (
              <div key={invite.id} style={{ borderTop: `1px solid ${LINE}`, padding: '14px 0' }}>
                <p style={{ margin: '0 0 10px' }}>
                  Join <strong>{invite.org_name}</strong> as {invite.role}
                </p>
                <div style={{ display: 'flex', gap: 10 }}>
                  <button style={buttonStyle(true)} disabled={busy} onClick={() => respond(invite, true)}>Accept</button>
                  <button style={buttonStyle(false)} disabled={busy} onClick={() => respond(invite, false)}>Decline</button>
                </div>
              </div>
            ))}
            {shown.length === 0 && !message && (
              <p style={{ color: MUTED }}>
                {token
                  ? 'This invite is not available for this account. It may be expired, used, or sent to another address.'
                  : 'No pending invites.'}
              </p>
            )}
            {shown.length === 0 && token && !message && (
              <button style={buttonStyle(false)} onClick={switchAccount}>Use another account</button>
            )}
            <p style={{ marginBottom: 0 }}><Link href="/dashboard" style={{ color: '#4a4fa3' }}>Go to dashboard</Link></p>
          </>
        )}
      </div>
    </div>
  );
}
