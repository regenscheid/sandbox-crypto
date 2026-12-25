<!-- SPDX-License-Identifier: MIT -->
<!-- An admin's Connect, Reconnect and Disconnect of an `oauth` server
     (docs/specs/managed-connectors-and-skills.md, MC-54 to MC-59, M7 as built), at the foot
     of its card. Connect and Reconnect ask first, beside their button, offering the scopes a
     call was refused for as boxes none of which is ticked. Their answer is a discovery,
     which the page follows until the server is registered and then offers Continue to sign
     in, a deliberate click; or the authorization server's sign-in page, opened in a new tab
     of this browser from the click that asked it, never in the workspace's own tab, with
     Continue to sign in to open it again. Disconnect says what becomes of the grant, and
     then what the registrar answered. Each names the connection's revision the page read:
     a change since is refused, read again and said. A member, and everyone without an admin
     group, sees them disabled with the reason. -->
<script lang="ts">
  import { untrack } from 'svelte';
  import { api, type ConnectAnswer } from '../lib/api';
  import type { ManagedOverview, ManagedServer, Shown } from '../lib/api-types';
  import {
    askedScopes,
    beganSignIn,
    connectBlock,
    disconnectBlock,
    endedSignIn,
    heldSignIn,
    isLive,
    offeredScopes,
    openAttempt,
    openSignIn,
    scopeRoom,
  } from '../lib/connections';
  import { formatTime } from '../lib/format';
  import { stale } from '../lib/managed';
  import { visible } from '../lib/text';
  import { managedBlock } from '../lib/viewer.svelte';
  import ConfirmAction from './ConfirmAction.svelte';
  import ErrorMessage from './ErrorMessage.svelte';
  import Popover from './Popover.svelte';

  let {
    server,
    found,
    overview,
    changed,
  }: {
    server: ManagedServer;
    found: Shown | null;
    overview: ManagedOverview;
    changed: () => Promise<void>;
  } = $props();

  /** How often a discovery this page asked is read, and for how long at most. */
  const POLL_MS = 2_000;
  const POLL_FOR_MS = 10 * 60_000;

  /** What this page began, with the connection's revision it began at: a discovery to
   * follow, a registration ready for the deliberate click that signs in, or a sign-in open
   * in another tab, whose URL (holding its state) the page keeps only to open it again,
   * and only while that sign-in is open. */
  type Flow =
    | { kind: 'discovering'; revision: number; scopes: string[]; since: number }
    | { kind: 'ready'; revision: number; scopes: string[] }
    | {
        kind: 'signing_in';
        revision: number;
        url: string;
        attempt: string | null;
        expires: string | null;
      };

  const live = $derived(isLive(found));
  const verb = $derived(live ? 'Reconnect' : 'Connect');
  const block = $derived(connectBlock(server, found, overview, managedBlock()));
  const unplug = $derived(disconnectBlock(found, overview, managedBlock()));
  const offered = $derived(found ? offeredScopes(found, server) : []);
  const asked = $derived(askedScopes(found, server));
  const room = $derived(scopeRoom(server));
  const step = $derived(found?.connection.step ?? null);
  const attempt = $derived(found ? openAttempt(found) : null);
  let open = $state(false);
  let busy = $state(false);
  let failure = $state<unknown>(null);
  /** The connection changed since the dialog opened: shown as it is now, to ask again. */
  let moved = $state(false);
  let seen = $state(0);
  let ticked = $state<string[]>([]);
  let flow = $state<Flow | null>(null);
  /** What a step outside the dialog met: a refusal, or that the connection changed. */
  let note = $state<string | null>(null);
  let noteFailure = $state<unknown>(null);
  /** What the disconnect's answer said of the grant upstream, shown while the registrar
   * revokes it; its outcome then shows in the card's facts. */
  let upstream = $state<string | null>(null);
  const other = $derived(open ? heldSignIn(server.name) : null);

  $effect(() => {
    if (open) {
      // Each opening asks afresh, about the connection as the page shows it now.
      failure = null;
      moved = false;
      ticked = [];
      seen = untrack(() => found?.revision ?? 0);
    }
  });

  // The page reads the connection again as it goes: a flow this page began ends once a
  // read at or past its revision shows the connection moved on, and the sign-in's URL is
  // dropped with it. A read begun before the flow's answer says nothing of it.
  $effect(() => {
    const read = found;
    const current = untrack(() => flow);
    if (current === null || read === null || read.revision < current.revision) return;
    const held = read.connection;
    if (current.kind === 'discovering') {
      if (held.step === 'ready')
        flow = { kind: 'ready', revision: read.revision, scopes: current.scopes };
      else if (held.step !== 'discovering') flow = null;
    } else if (current.kind === 'ready') {
      if (held.step !== 'ready') flow = null;
    } else {
      const expired = current.expires !== null && Date.parse(current.expires) < Date.now();
      if (held.step !== 'signing_in' || held.attempt !== current.attempt || expired) {
        flow = null;
        endedSignIn(server.name);
      }
    }
  });

  // A discovery this page asked is read every two seconds, as the CLI waits for it, until
  // it is no longer under way; the page then reads everything again.
  $effect(() => {
    if (flow?.kind !== 'discovering') return;
    const since = flow.since;
    const timer = setInterval(() => {
      if (Date.now() - since > POLL_FOR_MS) {
        flow = null;
        note = 'The discovery is taking long: the card shows its state as it goes.';
        return;
      }
      api
        .connection(server.name)
        .then((read) => {
          if (read.connection.step !== 'discovering') void changed();
        })
        .catch(() => undefined);
    }, POLL_MS);
    return () => clearInterval(timer);
  });

  /** A connect's answer: a discovery to follow, or a sign-in to open now, in the click. */
  function answered(answer: ConnectAnswer, scopes: string[]) {
    const url = answer.authorization_url;
    if (url === null) {
      // A discovery begins no sign-in, and the browser's binding is left as it was.
      flow = { kind: 'discovering', revision: answer.revision, scopes, since: Date.now() };
      return;
    }
    beganSignIn(server.name, answer.authorization_expires);
    flow = {
      kind: 'signing_in',
      revision: answer.revision,
      url,
      attempt: answer.connection.attempt,
      expires: answer.authorization_expires,
    };
    if (!openSignIn(url)) {
      flow = null;
      note = 'The workspace answered a sign-in address that is not https: it was not opened.';
    }
  }

  async function begin() {
    if (busy) return;
    busy = true;
    failure = null;
    moved = false;
    note = null;
    noteFailure = null;
    const scopes = offered.filter((scope) => ticked.includes(scope));
    try {
      answered(await api.connect(server.name, seen, scopes), scopes);
      open = false;
      void changed();
    } catch (caught) {
      if (stale(caught)) {
        await changed().catch(() => undefined);
        seen = untrack(() => found?.revision ?? 0);
        moved = true;
      } else failure = caught;
    } finally {
      busy = false;
    }
  }

  /** The deliberate click that signs in: the sign-in open already, opened again in a new
   * tab; or, once the discovery stands, the attempt asked and its page opened. */
  async function signIn() {
    const current = flow;
    if (current?.kind === 'signing_in') {
      openSignIn(current.url);
      return;
    }
    if (current?.kind !== 'ready' || busy) return;
    busy = true;
    note = null;
    noteFailure = null;
    // The connection as the card shows it now, which the click acts on.
    const read = found?.connection.step === 'ready' ? found.revision : current.revision;
    try {
      answered(await api.connect(server.name, read, current.scopes), current.scopes);
      void changed();
    } catch (caught) {
      if (stale(caught)) {
        flow = null;
        note =
          'The connection changed since the page read it, and nothing was done: the card shows it as it is now.';
        await changed().catch(() => undefined);
      } else noteFailure = caught;
    } finally {
      busy = false;
    }
  }

  function tick(scope: string, on: boolean) {
    ticked = on ? [...ticked, scope] : ticked.filter((item) => item !== scope);
  }
</script>

{#if flow?.kind === 'discovering'}
  <p class="connection-note" role="status">
    The registrar is finding its authorization server and registering a client: Continue to sign in
    appears here once it is ready.
  </p>
{:else if flow?.kind === 'ready'}
  <p class="connection-note" role="status">
    Registered: continue to sign in, in a new tab of this browser.
  </p>
{:else if flow?.kind === 'signing_in'}
  <p class="connection-note" role="status">
    Sign in in the tab this opened{flow.expires ? `, by ${formatTime(flow.expires)}` : ''}: once you
    consent, the authorization server sends that tab back to the workspace, and this card turns
    connected. No tab opened? Continue to sign in.
  </p>
{/if}
{#if upstream && step === 'disconnecting'}<p class="connection-note" role="status">
    {visible(upstream)}
  </p>{/if}
{#if note}<p class="connection-note problem" role="alert">{note}</p>{/if}
{#if noteFailure}<div class="connection-note"><ErrorMessage error={noteFailure} /></div>{/if}
{#if flow?.kind === 'ready' || flow?.kind === 'signing_in'}
  <button
    type="button"
    class="primary-button"
    disabled={busy || block !== null}
    title={block}
    onclick={() => void signIn()}
  >
    {busy ? 'Working…' : 'Continue to sign in'}
  </button>
{/if}
<Popover label={verb} bind:open keep={offered.length > 0} disabled={block !== null} title={block}>
  <h4>{verb} {visible(server.name)}</h4>
  {#if live}
    <p>
      Sign in again, in a new tab of this browser: the new grant replaces the old once it is
      installed, and the old one is then revoked. Until then its calls go on with the old grant.
    </p>
  {:else}
    <p>
      Sign in at its authorization server, in a new tab of this browser. The account you consent
      with is the one every project given this server calls as: one connection for the whole
      deployment.
    </p>
    {#if !found?.connection.registration}<p class="muted">
        First the registrar finds its authorization server and registers a client; Continue to sign
        in then appears on this card.
      </p>{/if}
  {/if}
  <p class="muted">
    {asked.length
      ? `It asks ${asked.map(visible).join(' ')}`
      : found?.connection.registration
        ? 'It asks no scope by name'
        : 'It asks the scopes the server names'}{offered.length ? ', and those you tick' : ''}. The
    sign-in completes only in this browser, within ten minutes.
  </p>
  {#if offered.length}
    <fieldset class="connection-scopes">
      <legend>Scopes a call was refused for, asked only if you tick them</legend>
      {#each offered as scope (scope)}
        <label class="tick">
          <input
            type="checkbox"
            checked={ticked.includes(scope)}
            disabled={busy || (!ticked.includes(scope) && ticked.length >= room)}
            onchange={(event) => tick(scope, event.currentTarget.checked)}
          /><code>{visible(scope)}</code>
        </label>
      {/each}
      {#if ticked.length >= room}<p class="muted">
          An attempt asks at most 32 scopes, the record's own among them.
        </p>{/if}
    </fieldset>
  {/if}
  {#if attempt && Date.parse(attempt.expires) > Date.now()}<p class="muted">
      The sign-in {visible(attempt.by)} began {attempt.way === 'cli'
        ? 'with the CLI'
        : 'in the app'}, open until {formatTime(attempt.expires)}, ends: a new one begins.
    </p>{/if}
  {#if other}<p class="muted">
      This browser's sign-in to {visible(other)} is still open. A browser completes one sign-in at a time:
      this leaves that one unable to complete here.
    </p>{/if}
  {#if moved}<p class="problem" role="alert">
      It changed since this opened, and nothing was done. The card shows it as it is now:
      {verb.toLowerCase()} again if you still want to.
    </p>{/if}
  {#if failure}<ErrorMessage error={failure} />{/if}
  <div class="buttons">
    <button type="button" class="primary-button" disabled={busy} onclick={() => void begin()}>
      {busy ? 'Working…' : `${verb} it`}
    </button>
    <button type="button" disabled={busy} onclick={() => (open = false)}>Cancel</button>
  </div>
</Popover>
{#if live || (step !== null && step !== 'ready')}
  <ConfirmAction
    label="Disconnect"
    confirm="Disconnect it"
    disabled={unplug !== null}
    title={unplug}
    revision={found?.revision ?? 0}
    refresh={changed}
    action={(read) =>
      api.disconnect(server.name, read).then((answer) => {
        flow = null;
        endedSignIn(server.name);
        upstream = answer.upstream;
        return changed();
      })}
  >
    <p>
      Disconnect <code>{visible(server.name)}</code>? It is held back from every project at once:
      their connectors stop offering its tools.
    </p>
    {#if !live && step !== 'exchanging'}
      <p>What is under way ends: it holds no grant yet.</p>
    {:else if found?.connection.registration?.revocation_endpoint}
      <p>
        The registrar then revokes its grant at the authorization server (RFC 7009), once its calls
        in flight end, and deletes the provider that holds its access token. The card says what the
        authorization server answered, revoked or not.
      </p>
    {:else}
      <p class="problem">
        Its authorization server names no revocation endpoint: the grant stays valid there until its
        owner revokes it, in the account's own settings for connected apps. Its provider is deleted
        here.
      </p>
    {/if}
    <p class="muted">Connect signs in again; its registration is kept for it.</p>
  </ConfirmAction>
{/if}

<style>
  .connection-note {
    flex-basis: 100%;
    margin: 0;
  }
  .connection-scopes {
    display: flex;
    flex-direction: column;
    gap: 4px;
    margin: 0;
    padding: 8px 10px;
    border: 1px solid var(--border);
    border-radius: 8px;
  }
  .connection-scopes legend {
    padding: 0 4px;
    font-size: 13px;
  }
  .tick {
    display: flex;
    align-items: center;
    gap: 6px;
  }
</style>
