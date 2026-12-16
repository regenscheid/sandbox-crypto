// SPDX-License-Identifier: MIT
/**
 * The managed connectors and skills as the pages show them
 * (docs/specs/managed-connectors-and-skills.md, MC-15, MC-16, MC-46 to MC-48): each state in
 * words, with who acts next (the operator, by a command or a file, or an admin, in the
 * app), the summary line's counts, every pending approval with its change, a policy entry
 * as YAML to copy, and who may change a record. The Settings page and the projects' pages
 * read the same answer (`GET /api/v0/managed`) through these, so that a server's state
 * reads alike wherever it is shown; an `oauth` server's connection (`connections.ts`) joins
 * the summary and the approvals where it waits.
 */
import type {
  JsonValue,
  ManagedAssignment,
  ManagedEvent,
  ManagedFetch,
  ManagedMeta,
  ManagedOverview,
  ManagedRevision,
  ManagedServer,
  ManagedSource,
  Shown,
} from './api-types';
import { formatCost, formatTime } from './format';
import { ApiError } from './http';
import { visible } from './text';

/** Whether `caught` is the store's refusal of a revision that is no longer the record's
 * (MC-3): the record changed since the page read it, and nothing was done. */
export function stale(caught: unknown): boolean {
  return (
    caught instanceof ApiError &&
    caught.status === 409 &&
    typeof caught.details.revision === 'number'
  );
}

/** Who moves a state on: the operator, with a command or a file; an admin, in the app;
 * or no one, as for a host on the floor. */
export type Mover = 'operator' | 'admin' | 'none' | null;

export interface StateWords {
  /** The state's key, such as `awaiting_policy`: what the summary counts by. */
  key: string;
  label: string;
  tone: 'ok' | 'warn' | 'failed' | 'info' | '';
  mover: Mover;
  /** What it means and what ends it. */
  detail: string;
}

const REASONS: Record<string, Omit<StateWords, 'key'>> = {
  awaiting_policy: {
    label: 'Awaiting policy approval',
    tone: 'warn',
    mover: 'operator',
    detail:
      "The project's policy revision in force does not declare the server, names it at another URL, or binds its headers to another provider: the operator stores a new revision with the entry below.",
  },
  awaiting_ceiling: {
    label: 'Awaiting the pool ceiling',
    tone: 'warn',
    mover: 'operator',
    detail:
      "The pool ceiling's servers or hosts do not admit it: the operator changes the ceiling, then the pool restarts.",
  },
  refused_floor: {
    label: 'Refused by the floor',
    tone: 'failed',
    mover: 'none',
    detail:
      'Its host is on the floor (an owner address, an admin host or a non-public host), which no approval changes.',
  },
  awaiting_credential: {
    label: 'Awaiting credential',
    tone: 'warn',
    mover: 'admin',
    detail:
      'No value of its credential is applied yet: an admin sets it, and the registrar puts it into its provider.',
  },
  awaiting_connection: {
    label: 'Awaiting connection',
    tone: 'warn',
    mover: 'admin',
    detail:
      'An OAuth server serves once an admin connects it: Connect, on its card in Settings → Connectors & skills, signs in at its authorization server.',
  },
  awaiting_auth_hosts: {
    label: 'Awaiting the auth host',
    tone: 'warn',
    mover: 'operator',
    detail:
      "Its connection's sign-in reaches a host the helper policy does not list: the operator lists it (Awaiting approval), and the registrar's discovery goes on at its next poll.",
  },
  awaiting_slot: {
    label: 'Awaiting a connector slot',
    tone: 'warn',
    mover: 'operator',
    detail:
      'Every connector slot is held: the operator raises the connector projects’ bound and renders the site.',
  },
  provider_not_attached: {
    label: 'Provider not attached',
    tone: 'warn',
    mover: 'operator',
    detail: "Its provider is not one the owner's configuration lets it attach.",
  },
  invalid_record: {
    label: 'Record cannot be read',
    tone: 'failed',
    mover: 'operator',
    detail: 'Its stored record no longer reads as one: the operator repairs it with the CLI.',
  },
  awaiting_classification: {
    label: 'Awaiting classification',
    tone: 'warn',
    mover: 'admin',
    detail:
      "Its connector lists its tools, and no run is offered them until an admin accepts a classification for this project, from a draft of the listing's hints.",
  },
  not_in_policy: {
    label: 'Not in policy',
    tone: 'warn',
    mover: 'operator',
    detail: "The project's policy, the floor or the ceiling leaves it out.",
  },
};

const STATES: Record<string, Omit<StateWords, 'key'>> = {
  served: {
    label: 'Served',
    tone: 'ok',
    mover: null,
    detail: "The project's connector serves it: runs are offered its tools.",
  },
  connector_unavailable: {
    label: 'Connector unavailable',
    tone: 'failed',
    mover: null,
    detail: "The project's connector is down or not yet made with it: runs wait for it.",
  },
  disabled: {
    label: 'Disabled',
    tone: '',
    mover: 'admin',
    detail:
      'Turned off for every project; its records are kept, and restoring it assigns it again.',
  },
  removed: { label: 'Removed', tone: '', mover: null, detail: 'Removed: kept as a tombstone.' },
  connecting: {
    label: 'Connecting',
    tone: 'info',
    mover: null,
    detail: 'A connection is under way: it serves no project until it is made.',
  },
  connected: {
    label: 'Connected',
    tone: 'ok',
    mover: null,
    detail:
      'It holds a grant, one connection for the whole deployment, whose access token the registrar refreshes at quiet moments.',
  },
  scope_needed: {
    label: 'Scope needed',
    tone: 'warn',
    mover: 'admin',
    detail:
      'A call was refused for scopes its grant lacks: an admin reconnects it, ticking the scopes to ask. Its calls go on with the scopes granted.',
  },
  reconnect_needed: {
    label: 'Reconnect needed',
    tone: 'failed',
    mover: 'admin',
    detail:
      'Its grant or client was refused, or its provider is gone: an admin reconnects it. Its calls fail once its access token expires.',
  },
  unknown: {
    label: 'State unknown',
    tone: '',
    mover: null,
    detail:
      "Control's status is not read here, so what the owners report (policy, ceiling, slots, classification) is not known.",
  },
  unreadable: REASONS.invalid_record!,
};

/** The managed records' answer, when it is one: an older server, or one that refused,
 * leaves the pages as they were without them. */
export function readOverview(found: unknown): ManagedOverview | null {
  const shaped = found as Partial<ManagedOverview> | null;
  return shaped !== null &&
    typeof shaped === 'object' &&
    Array.isArray(shaped.servers) &&
    Array.isArray(shaped.projects) &&
    Array.isArray(shaped.sources) &&
    typeof shaped.removed === 'object' &&
    shaped.removed !== null
    ? (shaped as ManagedOverview)
    : null;
}

/** A state or reason in words. */
export function stateWords(key: string): StateWords {
  const found = REASONS[key] ?? STATES[key];
  return found
    ? { key, ...found }
    : { key, label: visible(key.replaceAll('_', ' ')), tone: '', mover: null, detail: '' };
}

/** A server's state for one project: control's, where its status names it, else what the
 * records alone tell (`awaiting_credential`, `disabled`, or unknown). */
export function assignmentState(found: ManagedAssignment): StateWords {
  const control = found.control;
  if (control !== null) {
    if (control.state === 'not_in_policy') return stateWords(control.reason ?? 'not_in_policy');
    return stateWords(control.state);
  }
  return stateWords(found.meta.state);
}

/** The server's own state, as its record tells it: for every project. One the records do
 * not hold back is active, its state in each project shown beside the project. */
export function serverState(server: ManagedServer): StateWords {
  if (server.meta.status === 'disabled') return stateWords('disabled');
  if (server.meta.state === 'unknown')
    return {
      key: 'active',
      label: 'Active',
      tone: '',
      mover: null,
      detail: 'Its state in each project it is assigned to is shown beside the project.',
    };
  return stateWords(server.meta.state);
}

/** The credential's line (MC-46): who set it and when, and whether it is applied. */
export function credentialLine(server: ManagedServer): string {
  if (server.auth === 'none') return 'No credential: the server takes none.';
  if (server.auth === 'oauth')
    return 'Connected by an admin’s sign-in at its authorization server.';
  const held = server.credential;
  if (held === null || held.meta.status === 'removed') return 'Awaiting credential.';
  const by = held.set_by ? ` by ${visible(held.set_by)}` : '';
  const at = held.set_at ? ` ${formatTime(held.set_at)}` : '';
  switch (held.state) {
    case 'external':
      return `Managed by the operator in the provider ${visible(server.provider)} (external): rotated with the CLI or a file.`;
    case 'applied':
      return `Set${at}${by}; applied ${formatTime(held.applied_at ?? '')}.`;
    case 'failed':
      return `Set${at}${by}; the registrar could not apply it: ${visible(held.reason ?? 'no reason given')}.${held.applied_at ? ' The value applied before still serves.' : ''}`;
    default:
      return `Set${at}${by}; waiting for the registrar${held.reason ? `: ${visible(held.reason)}` : ''}.${held.applied_at || held.inherited ? ' The value in force serves until then.' : ''}`;
  }
}

/** The states of an `oauth` server's connection, which its connection's facts say: a
 * project's line names them without repeating what they mean. */
export const CONNECTION_STATES: ReadonlySet<string> = new Set([
  'awaiting_connection',
  'connected',
  'scope_needed',
  'reconnect_needed',
]);

/** The label of the file that owns a record, which the app may not change until it is
 * detached (MC-8); null for the app's and the CLI's own. */
export function fileLabel(meta: ManagedMeta | null | undefined): string | null {
  return meta?.owner.startsWith('file:') ? meta.owner.slice(5) : null;
}

/** Why a record may not be changed here: a file owns it; null when the app may. */
export function fileBlock(meta: ManagedMeta | null | undefined): string | null {
  const label = fileLabel(meta);
  return label === null
    ? null
    : `Owned by the file ${visible(label)}: change it there, or detach it to change it here.`;
}

/** The revision a change of `kind`/`name` names as the one it read (MC-3): the live
 * record's, a removed one's (its tombstone's last), or 0 for one never made. */
export function expectedOf(
  overview: ManagedOverview,
  kind: string,
  name: string,
  live: ManagedMeta | null | undefined,
): number {
  if (live && live.status !== 'removed') return live.revision;
  return overview.removed[kind]?.[name] ?? 0;
}

/** The origins this deployment's fetch owner fetches (MC-35), in words: "https", or
 * "https and SSH" (`or` for "https or SSH"). On a host it fetches both; the runtime
 * manager's fetch sandboxes in Kubernetes, https alone. */
export function fetchedOrigins(schemes: readonly string[], joined: 'and' | 'or' = 'and'): string {
  const named = schemes.map((item) => (item === 'ssh' ? 'SSH' : item));
  if (named.length < 2) return named[0] ?? 'https';
  return `${named.slice(0, -1).join(', ')} ${joined} ${named[named.length - 1]}`;
}

/** A fetch in words (MC-38): asked, running, waiting for its host, or how it ended. A
 * source's host is one this deployment's fetch owner fetches from (`schemes`); an origin
 * of any other kind is fetched by none, whatever the operator lists. */
export function fetchLine(
  found: ManagedFetch,
  host: string | null,
  schemes: readonly string[],
): string {
  const reason = typeof found.detail.reason === 'string' ? visible(found.detail.reason) : '';
  switch (found.state) {
    case 'asked':
      return `Asked by ${visible(found.asked_by)} ${formatTime(found.asked)}; waiting for its owner.`;
    case 'running':
      return `Fetching since ${formatTime(found.changed)}.`;
    case 'awaiting_source_host':
      return host
        ? `Waiting for the helper policy to list ${visible(host)}${reason ? `: ${reason}` : ''}.`
        : `Not fetched: this deployment fetches ${fetchedOrigins(schemes)} origins alone, and its origin is none of them. An admin changes its origin.`;
    case 'done':
      return `Fetched ${found.commit ? found.commit.slice(0, 12) : ''} ${formatTime(found.changed)}${found.detail.unchanged === true ? ', unchanged' : ''}.`;
    default:
      return `Failed ${formatTime(found.changed)}: ${reason || 'no reason given'}.`;
  }
}

/** A revision's license line (MC-40): its file and first line, or that it has none. */
export function licenseLine(license: Record<string, JsonValue> | null | undefined): string {
  if (!license || typeof license.file !== 'string') return 'No license file.';
  const line = typeof license.line === 'string' && license.line ? `: ${visible(license.line)}` : '';
  return `${visible(license.file)}${line}`;
}

export interface Approval {
  /** Where its row is: `server:NAME`, or `source:NAME`. */
  anchor: string;
  title: string;
  words: StateWords;
  project: string | null;
  entry: Record<string, JsonValue> | null;
  compared: string | null;
  command: string | null;
}

/** Every change that waits for the operator (MC-13): a server's per project, with its
 * entry and command, an `oauth` server's sign-in at a host the helper policy does not list
 * (MC-53), and a source's host the helper policy does not list. */
export function approvals(
  overview: ManagedOverview,
  connections: ReadonlyMap<string, Shown> | null = null,
): Approval[] {
  const found: Approval[] = [];
  for (const server of overview.servers) {
    if (server.meta.status !== 'active') continue;
    const held = server.auth === 'oauth' ? connections?.get(server.name)?.connection : undefined;
    if (held?.step === 'awaiting_auth_hosts' && held.host) {
      const host = visible(held.host);
      found.push({
        anchor: `server:${server.name}`,
        // The page shows a title through visible(), as each server's.
        title: `${server.name}'s sign-in at ${held.host}`,
        words: {
          ...stateWords('awaiting_auth_hosts'),
          detail: `Its connection's discovery reached ${host}, which the helper policy does not list: the operator adds it to the helper policy's auth-endpoints rule and stores it with \`sandbox-science-worker policy add --helpers\` (on a host, [mcp_direct] auth_hosts and up). The registrar goes on at its next poll.`,
        },
        project: null,
        entry: null,
        compared: null,
        command: null,
      });
    }
    for (const assigned of server.assignments) {
      const words = assignmentState(assigned);
      if (words.mover !== 'operator' && words.mover !== 'none') continue;
      const approval = assigned.control?.approval ?? null;
      found.push({
        anchor: `server:${server.name}`,
        title: `${server.name} in ${assigned.project}`,
        words,
        project: assigned.project,
        entry: approval?.entry ?? null,
        compared: approval?.compared ?? null,
        command: approval?.command ?? null,
      });
    }
  }
  for (const source of overview.sources) {
    const latest = source.fetches[0];
    // An origin with no host a fetch owner fetches from waits for an admin, not the operator.
    if (latest?.state !== 'awaiting_source_host' || source.host === null) continue;
    const host = visible(source.host);
    found.push({
      anchor: `source:${source.name}`,
      // The page shows a title through visible(), as each server's.
      title: `${source.name} from ${source.host}`,
      words: {
        key: 'awaiting_source_host',
        label: 'Awaiting the source’s host',
        tone: 'warn',
        mover: 'operator',
        detail: `The helper policy does not list ${host}: the operator adds it with \`sandbox-science-worker policy add --helpers\` (on a host, [skills] source_hosts and up). This deployment fetches ${fetchedOrigins(overview.source_schemes)} origins alone.`,
      },
      project: null,
      entry: null,
      compared: null,
      command: null,
    });
  }
  return found;
}

/** Why what the owners would have the operator approve is not known here (MC-16): control's
 * status is not read, so no server's approval can be shown; null when it is. A source's
 * host waiting for the helper policy is known all the same, from its fetch. */
export function approvalsUnknown(overview: ManagedOverview): string | null {
  return overview.status_unavailable
    ? `What the servers wait for the operator to approve is not known here: ${visible(overview.status_unavailable)}.`
    : null;
}

/** A fetched revision in a line (MC-40): its hash, when, its skills, and where it was
 * fetched from, said first when that is not the source's origin now. */
export function revisionLine(found: ManagedRevision): string {
  const hash = (found.commit ?? found.archive_sha256 ?? '').slice(0, 12);
  const from = `${visible(found.origin)}${found.ref ? ` at ${visible(found.ref)}` : ''}`;
  const where = found.other_origin ? `from another origin, ${from}` : `from ${from}`;
  return `${hash} · ${formatTime(found.created)} · ${found.skills} skills · ${where}`;
}

const SECRETLIKE = /^[A-Za-z0-9+/=]{24,}$/;

/** Whether a header's name or a provider key looks like a value pasted in its place: a
 * run of 24 or more letters and digits, both, with no dash or underscore, which a name
 * seldom is. A value belongs in its sealed field: a name is shown to every member and
 * kept in the events. */
export function looksSecret(name: string): boolean {
  const trimmed = name.trim();
  return SECRETLIKE.test(trimmed) && /[0-9]/.test(trimmed) && /[A-Za-z]/.test(trimmed);
}

export interface Count {
  key: string;
  label: string;
  count: number;
  /** The first row it counts, to link to. */
  anchor: string;
}

/** The summary line (MC-46): counts by state, each linking to its first row. An `oauth`
 * server's connection counts where it waits for the operator's auth host, or, assigned to
 * projects that it serves meanwhile, for an admin's reconnect. */
export function summary(
  overview: ManagedOverview,
  connections: ReadonlyMap<string, Shown> | null = null,
): Count[] {
  const counts = new Map<string, Count>();
  const add = (words: { key: string; label: string }, anchor: string) => {
    const found = counts.get(words.key);
    if (found) found.count += 1;
    else counts.set(words.key, { key: words.key, label: words.label, count: 1, anchor });
  };
  for (const server of overview.servers) {
    const anchor = `server:${server.name}`;
    if (server.meta.status === 'disabled') add(stateWords('disabled'), anchor);
    else if (server.assignments.length === 0) add(serverState(server), anchor);
    for (const assigned of server.assignments)
      if (server.meta.status === 'active') add(assignmentState(assigned), anchor);
    if (server.auth !== 'oauth' || server.meta.status !== 'active') continue;
    const held = connections?.get(server.name)?.connection;
    const counted = server.assignments.map((assigned) => assignmentState(assigned).key);
    if (held?.step === 'awaiting_auth_hosts') add(stateWords('awaiting_auth_hosts'), anchor);
    else if (
      server.assignments.length &&
      (held?.state === 'scope_needed' || held?.state === 'reconnect_needed') &&
      !counted.includes(held.state)
    )
      add(stateWords(held.state), anchor);
  }
  for (const source of overview.sources) {
    const latest = source.fetches[0];
    const anchor = `source:${source.name}`;
    if (latest?.state === 'failed') add({ key: 'fetch_failed', label: 'Fetch failed' }, anchor);
    else if (latest?.state === 'awaiting_source_host' && source.host === null)
      add({ key: 'origin_not_fetched', label: 'Origin not fetched' }, anchor);
    else if (latest?.state === 'awaiting_source_host')
      add({ key: 'awaiting_source_host', label: 'Awaiting the source’s host' }, anchor);
    else if (latest && latest.state !== 'done')
      add({ key: 'fetching', label: 'Fetch open' }, anchor);
  }
  const order = ['served', 'unknown'];
  return [...counts.values()]
    .filter((item) => item.key !== 'unknown' && item.key !== 'active')
    .sort((a, b) => order.indexOf(a.key) - order.indexOf(b.key) || a.key.localeCompare(b.key));
}

/** The summary's word for a count: "2 awaiting policy approval". */
export function countText(item: Count): string {
  return `${item.count} ${item.label.charAt(0).toLowerCase()}${item.label.slice(1)}`;
}

const PLAIN = /^[A-Za-z_][A-Za-z0-9_-]*$/;
const KEYWORDS = new Set(['true', 'false', 'null', 'yes', 'no', 'on', 'off', 'y', 'n', '~']);

function scalar(value: JsonValue): string {
  if (value === null) return 'null';
  if (typeof value === 'string')
    return PLAIN.test(value) && !KEYWORDS.has(value.toLowerCase()) ? value : JSON.stringify(value);
  return JSON.stringify(value);
}

function block(value: JsonValue, indent: string): string[] {
  if (value !== null && typeof value === 'object' && !Array.isArray(value)) {
    return Object.entries(value).flatMap(([key, item]) => {
      const name = scalar(key);
      if (item !== null && typeof item === 'object' && Object.keys(item).length > 0)
        return [`${indent}${name}:`, ...block(item, indent + '  ')];
      return [`${indent}${name}: ${Array.isArray(item) ? JSON.stringify(item) : scalar(item)}`];
    });
  }
  return [`${indent}${scalar(value)}`];
}

/** A policy entry (MC-16) as the YAML a policy revision takes: `mcp.servers.<name>` as
 * nested keys, every string that YAML could read as something else quoted. */
export function entryYaml(entry: Record<string, JsonValue>): string {
  const nested: Record<string, JsonValue> = {};
  for (const [path, value] of Object.entries(entry)) {
    const parts = path.startsWith('mcp.servers.')
      ? ['mcp', 'servers', path.slice('mcp.servers.'.length)]
      : [path];
    let at: Record<string, JsonValue> = nested;
    for (const part of parts.slice(0, -1)) {
      const next = at[part];
      at[part] = next !== null && typeof next === 'object' && !Array.isArray(next) ? next : {};
      at = at[part] as Record<string, JsonValue>;
    }
    at[parts[parts.length - 1]!] = value;
  }
  return block(nested, '').join('\n') + '\n';
}

/** The connector projects against the operator's bound: "3 of 8 slots". */
export function slots(overview: ManagedOverview): string {
  const used = overview.projects.filter(
    (item) => item.connector_project && item.connector_project.status !== 'removed',
  ).length;
  return overview.max === null
    ? `${used} connector ${used === 1 ? 'project' : 'projects'}`
    : `${used} of ${overview.max} slots`;
}

/** The managed sources a project may pin: git or archive sources with fetched revisions. */
export function pinnable(overview: ManagedOverview): ManagedSource[] {
  return overview.sources.filter(
    (source) => source.meta.status === 'active' && source.revisions.length > 0,
  );
}

const text = (value: unknown): string | null =>
  typeof value === 'string' ? visible(value) : typeof value === 'number' ? String(value) : null;

/** What an event did, in a line: the fields it changed, a status or owner moved, the
 * project, revision or fetch it names, or why it was refused. Never a value: no event
 * holds one (MC-43). */
export function eventDetail(event: ManagedEvent): string {
  const detail = event.detail;
  if (event.outcome === 'refused') return `Refused: ${text(detail.reason) ?? 'no reason kept'}`;
  const parts: string[] = [];
  const changes = detail.changes;
  if (changes !== null && typeof changes === 'object' && !Array.isArray(changes)) {
    const keys = Object.keys(changes);
    if (keys.length) parts.push(`changed ${keys.map(visible).join(', ')}`);
  }
  for (const key of ['status', 'owner'] as const) {
    const moved = detail[key];
    if (Array.isArray(moved) && moved.length === 2)
      parts.push(`${key} ${moved.map((item) => text(item) ?? '?').join(' → ')}`);
  }
  const named: [string, string][] = [
    ['undoes', 'undoes event'],
    ['project', 'project'],
    ['revision', 'revision'],
    ['fetch', 'fetch'],
    ['state', ''],
    ['with', 'with'],
    // A connection's (MC-60): what is under way, a host to list, an outcome, an OAuth error.
    ['step', 'step'],
    ['host', 'host'],
    ['outcome', ''],
    ['revocation', 'revocation'],
    ['error', 'error'],
    ['reason', ''],
  ];
  for (const [key, word] of named) {
    const value = text(detail[key]);
    if (value === null) continue;
    const shown = key === 'revision' ? value.slice(0, 12) : value;
    parts.push(word ? `${word} ${shown}` : shown);
  }
  if (detail.by === 'registrar') parts.push('reported by the registrar');
  return parts.join(' · ');
}

/** A fetch's import pass in words (MC-39): what it took, or why it did not run. */
export function passLine(detail: Record<string, JsonValue>): string | null {
  const ran = detail.pass;
  if (ran === null || typeof ran !== 'object' || Array.isArray(ran)) return null;
  const said = ran as Record<string, JsonValue>;
  if (typeof said.skipped === 'string') return `Model pass skipped: ${visible(said.skipped)}`;
  if (typeof said.refused === 'string') return `Model pass refused: ${visible(said.refused)}`;
  const tokens =
    typeof said.estimated === 'number' ? `about ${said.estimated.toLocaleString()} tokens` : '';
  const derived = said.derived as Record<string, JsonValue> | null | undefined;
  const cost =
    derived && typeof derived === 'object' && typeof derived.cost === 'number'
      ? `, ${formatCost(derived.cost)}`
      : '';
  return `Model pass: ${tokens || 'ran'}${cost}`;
}
