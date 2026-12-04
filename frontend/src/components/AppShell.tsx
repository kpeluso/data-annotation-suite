'use client';
import { ReactNode, createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import Link from 'next/link';
import { usePathname, useRouter } from 'next/navigation';
import { api, put, toApiError } from '@/lib/api';
import { useApi } from '@/lib/useApi';
import type { Me, ProjectRef } from '@/lib/types';
import { ErrorState, Loading } from './ui';

interface Session {
  me: Me;
  reloadMe: () => Promise<void>;
  orgId: string | null;
  project: ProjectRef | null;
  /** Pages that learn their project late (batch / episode pages) call this so the shell follows. */
  setProjectId: (id: string) => void;
}
const Ctx = createContext<Session | null>(null);
export function useSession(): Session {
  const s = useContext(Ctx);
  if (!s) throw new Error('useSession outside AppShell');
  return s;
}
/** Tell the shell which project the current page belongs to. */
export function useCurrentProject(projectId: string | undefined | null) {
  const { setProjectId } = useSession();
  useEffect(() => {
    if (projectId) setProjectId(projectId);
  }, [projectId, setProjectId]);
}

export default function AppShell({ children }: { children: ReactNode }) {
  const me = useApi<Me>('/api/auth/me');
  const pathname = usePathname() || '/';
  const router = useRouter();
  const [projectId, setProjectIdState] = useState<string | null>(null);
  const [orgChoice, setOrgChoice] = useState<string | null>(null);
  const [menu, setMenu] = useState(false);
  const [signingOut, setSigningOut] = useState(false);
  const [switching, setSwitching] = useState(false);
  const [switchError, setSwitchError] = useState<string | null>(null);
  const menuRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    setProjectIdState(localStorage.getItem('das.project'));
    setOrgChoice(localStorage.getItem('das.org'));
  }, []);
  const setProjectId = useCallback((id: string) => {
    setProjectIdState(id);
    localStorage.setItem('das.project', id);
  }, []);
  useEffect(() => {
    const m = /^\/projects\/([0-9a-f-]{36})/.exec(pathname);
    if (m) setProjectId(m[1]);
  }, [pathname, setProjectId]);
  useEffect(() => {
    if (!menu) return;
    const close = (e: MouseEvent) => {
      if (!menuRef.current?.contains(e.target as Node)) setMenu(false);
    };
    document.addEventListener('mousedown', close);
    return () => document.removeEventListener('mousedown', close);
  }, [menu]);

  const data = me.data;
  const session = useMemo<Session | null>(() => {
    if (!data) return null;
    const project = data.projects.find((p) => p.id === projectId) || null;
    const orgId = project?.org_id || (data.orgs.find((o) => o.id === orgChoice)?.id ?? data.orgs[0]?.id ?? null);
    const inOrg = data.projects.filter((p) => !orgId || p.org_id === orgId);
    return { me: data, reloadMe: me.reload, orgId, project: project || inOrg[0] || null, setProjectId };
  }, [data, projectId, orgChoice, me.reload, setProjectId]);

  if (me.loading && !data) return <div className="boot"><Loading label="Loading your workspace…" /></div>;
  if (me.error && !data) return <div className="boot"><ErrorState error={me.error} onRetry={me.reload} what="your session" /></div>;
  if (!session) return null;

  const { project, orgId } = session;
  const projects = session.me.projects.filter((p) => !orgId || p.org_id === orgId);
  const roles = new Set(session.me.projects.flatMap((p) => p.roles));
  const orgAdmin = session.me.orgs.some((o) => o.role === 'owner' || o.role === 'admin');
  const showReports = roles.has('customer') || roles.has('admin');
  const adminProject = project?.roles.includes('admin') ? project : session.me.projects.find((p) => p.roles.includes('admin'));
  const customerOnly = roles.size > 0 && [...roles].every((r) => r === 'customer');
  const immersive = /^\/episodes\/[^/]+\/(annotate|review|adjudicate)/.test(pathname);

  async function signOut() {
    setSigningOut(true);
    try {
      await api('/api/auth/logout', { method: 'POST', noAuthRedirect: true });
    } catch {
      /* the session is gone either way */
    }
    window.location.assign('/login');
  }
  async function switchPerspective(value: string) {
    setSwitching(true);
    setSwitchError(null);
    try {
      await put('/api/auth/perspective', { view_as: value || null });
      // Every page was loaded with the old permissions; start again from the home page of the new role.
      window.location.assign('/');
    } catch (e) {
      setSwitchError(toApiError(e).message);
      setSwitching(false);
    }
  }
  const god = session.me.god;
  const nav: { href: string; label: string; active: boolean; show: boolean }[] = [
    { href: '/', label: 'My work', active: pathname === '/', show: !customerOnly },
    { href: '/projects', label: 'Projects', active: /^\/(projects|batches|episodes)/.test(pathname) && !/\/admin/.test(pathname), show: !customerOnly || orgAdmin },
    { href: '/reports', label: 'Reports', active: pathname.startsWith('/reports'), show: showReports },
    { href: adminProject ? `/projects/${adminProject.id}/admin` : '#', label: 'Admin', active: /\/admin/.test(pathname), show: !!adminProject },
  ];

  return (
    <Ctx.Provider value={session}>
      <div className={`shell${immersive ? ' immersive' : ''}`}>
        <header className="topbar">
          <Link href="/" className="brand" aria-label="Home">
            <span className="brand-mark sm" aria-hidden>◧</span>
            <span className="brand-name">Annotation&nbsp;Suite</span>
          </Link>
          <div className="switchers">
            {session.me.orgs.length > 1 ? (
              <label className="switch">
                <span className="sr-only">Organization</span>
                <select
                  value={orgId || ''}
                  onChange={(e) => {
                    localStorage.setItem('das.org', e.target.value);
                    setOrgChoice(e.target.value);
                    const first = session.me.projects.find((p) => p.org_id === e.target.value);
                    if (first) {
                      setProjectId(first.id);
                      router.push(`/projects/${first.id}`);
                    } else router.push('/projects');
                  }}
                >
                  {session.me.orgs.map((o) => <option key={o.id} value={o.id}>{o.name}</option>)}
                </select>
              </label>
            ) : (
              <span className="org-name" title="Organization">{session.me.orgs[0]?.name || 'No organization'}</span>
            )}
            <span className="sep" aria-hidden>/</span>
            {projects.length > 0 ? (
              <label className="switch">
                <span className="sr-only">Project</span>
                <select
                  value={project?.id || ''}
                  onChange={(e) => {
                    setProjectId(e.target.value);
                    router.push(`/projects/${e.target.value}`);
                  }}
                >
                  {projects.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
                </select>
              </label>
            ) : (
              <span className="muted">no projects</span>
            )}
            {project && <span className="role-tags">{project.roles.map((r) => <span key={r} className="chip tone-slate">{r}</span>)}</span>}
          </div>
          <nav className="topnav" aria-label="Main (compact)">
            {nav.filter((n) => n.show).map((n) => (
              <Link key={n.label} href={n.href} className={n.active ? 'active' : ''}>{n.label}</Link>
            ))}
          </nav>
          {god && (
            <label className={`godswitch${god.view_as ? ' on' : ''}`} title={switchError || 'God mode: see and use the site as any role. Only you see this switch.'}>
              <span className="godswitch-label" aria-hidden>{switchError ? 'Switch failed' : 'View as'}</span>
              <span className="sr-only">View the site as a role</span>
              <select value={god.view_as || ''} disabled={switching} onChange={(e) => switchPerspective(e.target.value)}>
                <option value="">Myself (real roles)</option>
                {god.perspectives.map((x) => <option key={x.value} value={x.value}>{x.label}</option>)}
              </select>
            </label>
          )}
          <div className="usermenu" ref={menuRef}>
            <button className="btn ghost" aria-haspopup="menu" aria-expanded={menu} onClick={() => setMenu((v) => !v)}>
              <span className="avatar" aria-hidden>{(session.me.user.display_name || session.me.user.email).slice(0, 1).toUpperCase()}</span>
              <span className="user-name">{session.me.user.display_name || session.me.user.email}</span>
              <span aria-hidden>▾</span>
            </button>
            {menu && (
              <div className="menu" role="menu">
                <div className="menu-head">
                  <strong>{session.me.user.display_name}</strong>
                  <span className="muted">{session.me.user.email}</span>
                </div>
                {session.me.email_mode === 'dev_mailbox' && <div className="menu-note">Dev mode: sign-in emails go to the dev mailbox.</div>}
                <button role="menuitem" className="menu-item" onClick={signOut} disabled={signingOut}>{signingOut ? 'Signing out…' : 'Sign out'}</button>
              </div>
            )}
          </div>
        </header>
        <div className="shell-body">
          <nav className="sidenav" aria-label="Main">
            {nav.filter((n) => n.show).map((n) => (
              <Link key={n.label} href={n.href} className={n.active ? 'active' : ''} aria-current={n.active ? 'page' : undefined}>{n.label}</Link>
            ))}
          </nav>
          <main className="content">{children}</main>
        </div>
      </div>
    </Ctx.Provider>
  );
}
