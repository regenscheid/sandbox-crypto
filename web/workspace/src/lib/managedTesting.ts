// SPDX-License-Identifier: MIT
/**
 * A deployment's managed records as `GET /api/v0/managed` answers them, for the tests of
 * the pages that show them: an interactive `bearer` server awaiting its policy in `p1`,
 * with the entry and command; a file's `headers` server served there, its provider the
 * operator's; an OAuth server awaiting its connection; a connector project `p1` and a
 * project `p2`; a git source fetched and pinned in `p1`, and a file's source waiting for
 * its host. `shown` makes an `oauth` server's connection as `GET /api/v0/managed/connections`
 * answers it, in any state.
 */
import type {
  ConnectionShown,
  ManagedMeta,
  ManagedOverview,
  Registration,
  Shown,
} from './api-types';

export const ENTRY = {
  'mcp.servers.notes': {
    url: 'https://notes.example.test/mcp',
    revision: '2025-11-25',
    auth: { mode: 'bearer', provider: 'ss-mcp-notes', header: 'Authorization', key: 'NOTES_TOKEN' },
    classification: 'accepted',
  },
};
export const COMMAND = 'kubectl exec -i deploy/atlas-pool -c worker -- policy add --project p1';

export function meta(revision: number, owner = 'interactive', state = 'unknown'): ManagedMeta {
  return {
    revision,
    owner,
    status: 'active',
    state,
    detached_from: null,
    changed: '2026-12-15T10:00:00+00:00',
    applied: owner.startsWith('file:') ? 'd'.repeat(64) : null,
  };
}

export function managedOverview(): ManagedOverview {
  return {
    observed_at: '2026-12-15T10:00:00Z',
    admin_group: 'atlas-admins',
    app_credentials: true,
    sealing_key: true,
    max: 8,
    source_schemes: ['https', 'ssh'],
    status_at: '2026-12-15T10:00:00Z',
    status_unavailable: null,
    invalid: [],
    removed: { assignment: { 'p2/notes': 2 } },
    pass_tokens: 0,
    pass_cost: null,
    servers: [
      {
        name: 'notes',
        meta: meta(1),
        url: 'https://notes.example.test/mcp',
        host: 'notes.example.test',
        mcp_revision: '2025-11-25',
        auth: 'bearer',
        headers: { Authorization: 'NOTES_TOKEN' },
        scheme: 'Bearer',
        scopes: [],
        provider: 'ss-mcp-notes',
        adopted: false,
        about: 'The lab notes',
        index: true,
        behind: {},
        credential: {
          meta: meta(2, 'interactive', 'applied'),
          keys: ['NOTES_TOKEN'],
          state: 'applied',
          set_by: 'authentik:carol',
          set_at: '2026-12-15T09:00:00+00:00',
          applied_at: '2026-12-15T09:01:00+00:00',
          inherited: false,
          provider: 'ss-mcp-notes',
          provider_revision: '7',
          reason: null,
          sealed_to: 'a'.repeat(64),
        },
        assignments: [
          {
            project: 'p1',
            meta: meta(1),
            control: {
              state: 'not_in_policy',
              reason: 'awaiting_policy',
              since: null,
              approval: { entry: ENTRY, compared: 'sha256:' + 'b'.repeat(64), command: COMMAND },
            },
          },
        ],
      },
      {
        name: 'portal',
        meta: meta(3, 'file:atlas-test'),
        url: 'https://portal.example.test/mcp',
        host: 'portal.example.test',
        mcp_revision: '2025-11-25',
        auth: 'headers',
        headers: { 'CF-Access-Client-Id': 'CF_ID', 'CF-Access-Client-Secret': 'CF_SECRET' },
        scheme: null,
        scopes: [],
        provider: 'crypto-portal',
        adopted: true,
        about: 'Cryptography research servers',
        index: true,
        behind: {},
        credential: {
          meta: meta(1, 'file:atlas-test', 'external'),
          keys: ['CF_ID', 'CF_SECRET'],
          state: 'external',
          set_by: null,
          set_at: null,
          applied_at: null,
          inherited: false,
          provider: null,
          provider_revision: null,
          reason: null,
          sealed_to: null,
        },
        assignments: [
          {
            project: 'p1',
            meta: meta(1, 'file:atlas-test'),
            control: { state: 'served', reason: null, since: null, approval: null },
          },
        ],
      },
      {
        name: 'oauth-server',
        meta: meta(1, 'interactive', 'awaiting_connection'),
        url: 'https://oauth.example.test/mcp',
        host: 'oauth.example.test',
        mcp_revision: '2025-11-25',
        auth: 'oauth',
        headers: {},
        scheme: null,
        scopes: ['read'],
        provider: 'ss-mcp-oauth-server',
        adopted: false,
        about: '',
        index: true,
        behind: {},
        credential: null,
        assignments: [],
      },
    ],
    projects: [
      {
        project: 'p1',
        known: true,
        connector_project: meta(1),
        open_sessions: 2,
        connector: { connected: true, since: '2026-12-15T09:00:00Z' },
      },
      { project: 'p2', known: true, connector_project: null, open_sessions: 0, connector: null },
    ],
    sources: [
      {
        name: 'pack',
        meta: meta(1),
        kind: 'git',
        origin: 'https://github.com/owner/pack',
        host: 'github.com',
        ref: 'main',
        path: null,
        model_pass: false,
        fetches: [
          {
            fetch: 4,
            ref: 'main',
            state: 'done',
            commit: 'c'.repeat(40),
            import_id: 9,
            asked_by: 'authentik:carol',
            asked: '2026-12-15T09:30:00+00:00',
            changed: '2026-12-15T09:31:00+00:00',
            detail: {
              unchanged: false,
              license: { file: 'LICENSE', line: 'MIT License' },
              signed: ['commit'],
            },
          },
        ],
        revisions: [
          {
            import_id: 9,
            commit: 'c'.repeat(40),
            archive_sha256: null,
            created: '2026-12-15T09:31:00+00:00',
            skills: 2,
            license: { file: 'LICENSE', line: 'MIT License' },
            origin: 'https://github.com/owner/pack',
            ref: 'main',
            other_origin: false,
          },
        ],
        pins: [
          {
            project: 'p1',
            import_id: 9,
            revision: 'c'.repeat(40),
            pinned: 1,
            owner: 'interactive',
          },
        ],
      },
      {
        name: 'site-pack',
        meta: meta(1, 'file:site'),
        kind: 'git',
        origin: 'https://git.example.org/site/pack.git',
        host: 'git.example.org',
        ref: null,
        path: 'skills',
        model_pass: false,
        fetches: [
          {
            fetch: 5,
            ref: null,
            state: 'awaiting_source_host',
            commit: null,
            import_id: null,
            asked_by: 'file:site',
            asked: '2026-12-15T09:40:00+00:00',
            changed: '2026-12-15T09:40:00+00:00',
            detail: {},
          },
        ],
        revisions: [],
        pins: [],
      },
    ],
  };
}

/** What the registrar's discovery found of the OAuth server: an issuer, its endpoints on
 * its own host, and the client it registered for this workspace's callback. */
export const REGISTRATION: Registration = {
  issuer: 'https://auth.example.test',
  authorization_endpoint: 'https://auth.example.test/authorize',
  token_endpoint: 'https://auth.example.test/token',
  revocation_endpoint: 'https://auth.example.test/revoke',
  resource: 'https://oauth.example.test/mcp',
  scopes: ['read'],
  supported: ['read', 'write', 'admin'],
  iss_required: true,
  auth_method: 'none',
  client_id: 'client-1',
  redirect_uri: 'http://127.0.0.1:8200/oauth/callback/oauth-server/ssssssssssssssssssssss',
  secret: null,
};

/** The OAuth server's connection at `revision`: not connected unless `connection` says
 * otherwise, with no open attempt unless `attempt` names one. */
export function shown(
  revision: number,
  connection: Partial<ConnectionShown> = {},
  more: Partial<Omit<Shown, 'connection'>> = {},
): Shown {
  return {
    server: 'oauth-server',
    revision,
    changed: '2026-12-15T10:00:00+00:00',
    attempt: null,
    revocation_endpoint: connection.registration?.revocation_endpoint ?? null,
    ...more,
    connection: {
      state: 'awaiting_connection',
      step: null,
      reason: null,
      host: null,
      discovery: null,
      redirect_uri: null,
      by: null,
      registration: null,
      attempt: null,
      refused_client: false,
      scopes: [],
      wanted: [],
      expires_at: null,
      connected_by: null,
      connected_at: null,
      refreshed_at: null,
      refresh_failure: null,
      revocation: null,
      revoking: 0,
      made_for: null,
      ...connection,
    },
  };
}

/** A live connection: connected by carol, granted `read`, its token expiring in an hour. */
export function connected(revision: number, connection: Partial<ConnectionShown> = {}): Shown {
  return shown(revision, {
    state: 'connected',
    registration: REGISTRATION,
    scopes: ['read'],
    expires_at: Date.now() + 3_600_000,
    connected_by: 'authentik:carol',
    connected_at: '2026-12-15T09:00:00+00:00',
    refreshed_at: '2026-12-15T09:50:00+00:00',
    made_for: 'https://oauth.example.test/mcp',
    ...connection,
  });
}
