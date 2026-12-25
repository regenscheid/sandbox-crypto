<!-- SPDX-License-Identifier: MIT -->
<script lang="ts">
  import { guardPendingUploads } from './lib/uploadDrafts.svelte';
  import { focusPanel } from './lib/focusPanel';
  import { api } from './lib/api';
  import { places } from './lib/places';
  import { setViewer, viewer } from './lib/viewer.svelte';
  import { onSignOut } from './lib/session';
  import WorkspaceSidebar from './views/WorkspaceSidebar.svelte';
  import Icon from './views/Icon.svelte';
  import { parseRoute } from './lib/router';
  import DocumentView from './views/DocumentView.svelte';
  import HistoryView from './views/HistoryView.svelte';
  import PdfView from './views/PdfView.svelte';
  import FindingView from './views/FindingView.svelte';
  import FrontierList from './views/FrontierList.svelte';
  import FrontierView from './views/FrontierView.svelte';
  import LedgerBoard from './views/LedgerBoard.svelte';
  import MemoryPage from './views/MemoryPage.svelte';
  import SkillsPage from './views/SkillsPage.svelte';
  import McpServices from './views/McpServices.svelte';
  import MonitorPage from './views/MonitorPage.svelte';
  import ProjectUsage from './views/ProjectUsage.svelte';
  import MessageView from './views/MessageView.svelte';
  import IssueList from './views/IssueList.svelte';
  import ProjectList from './views/ProjectList.svelte';
  import ProjectView from './views/ProjectView.svelte';
  import RunEventsView from './views/RunEventsView.svelte';
  import RunFilesView from './views/RunFilesView.svelte';
  import RunTreeView from './views/RunTreeView.svelte';
  import SessionView from './views/SessionView.svelte';
  import ProjectMath from './views/ProjectMath.svelte';
  import LoggedOut from './views/LoggedOut.svelte';
  import DocumentsPage from './views/DocumentsPage.svelte';
  import ArtifactsPage from './views/ArtifactsPage.svelte';
  import ArtifactRevisionView from './views/ArtifactRevisionView.svelte';
  import SettingsPage from './views/SettingsPage.svelte';
  import ManagedPage from './views/ManagedPage.svelte';

  let hash = $state(window.location.hash);
  const route = $derived(parseRoute(hash));
  // The route's project and session as plain values, for views' props: a prop such as
  // `projectId={routeProject}` re-reads `route`, which each change of the address
  // replaces, and restarted every view's reads in the same project (choosing a ledger
  // entry emptied the ledger list). '' where the route has none.
  const routeProject = $derived('project' in route ? route.project : '');
  const routeSession = $derived('session' in route ? route.session : '');
  /** Why the page's session ended: the user logged out, or the server answered 401 (the
   *  session timed out, was logged out elsewhere, or the server restarted). */
  let ended = $state<'logout' | 'ended' | null>(null);
  const loggedOut = $derived(ended !== null);
  /** How the session had logged in, as `/me` answered before it ended. */
  let endedLogin = $state<'token' | 'forward' | null>(null);
  /** Authentik's sign-out, when the session was an Authentik login's (D104). */
  let signOutAt = $state<string | null>(null);
  let navigationOpen = $state(window.innerWidth > 760);
  let narrow = $state(window.innerWidth <= 760);
  const inSession = $derived(
    route.view === 'session' ||
      route.view === 'review' ||
      route.view === 'agent' ||
      route.view === 'session_usage',
  );
  function closeDrawer() {
    if (window.innerWidth <= 760) navigationOpen = false;
  }

  // The view changes with the address, and Back and Forward bring it back to its place.
  $effect(() =>
    places.follow(() => {
      hash = window.location.hash;
    }),
  );

  $effect(() => {
    // Who the session is, for the sidebar's name and the admin-only buttons (D104).
    api.me().then(setViewer, () => setViewer(null));
  });

  $effect(() =>
    onSignOut(() => {
      endedLogin = viewer.current?.login ?? null;
      ended ??= 'ended';
    }),
  );

  async function logout() {
    ended = 'logout';
    signOutAt = (await api.logout()).sign_out;
  }
</script>

<svelte:window
  onbeforeunload={guardPendingUploads}
  onresize={() => {
    narrow = window.innerWidth <= 760;
  }}
  onkeydown={(event) => {
    if (event.key === 'Escape' && window.innerWidth <= 760) navigationOpen = false;
  }}
/>
<a
  class="skip-link"
  href="#workspace-content"
  onclick={(event) => {
    event.preventDefault();
    document.getElementById('workspace-content')?.focus();
  }}
>
  Skip to content
</a>
<div
  class="workspace-shell"
  class:nav-open={navigationOpen && !loggedOut}
  class:nav-closed={!navigationOpen && !loggedOut}
>
  {#if !loggedOut}
    <div
      class="sidebar-slot"
      id="workspace-navigation"
      hidden={!navigationOpen}
      use:focusPanel={{
        active: navigationOpen && narrow,
        close: () => {
          navigationOpen = false;
        },
      }}
      role={narrow ? 'dialog' : undefined}
      aria-modal={narrow && navigationOpen ? true : undefined}
      aria-label="Workspace navigation"
      tabindex="-1"
    >
      {#if narrow}<button
          class="drawer-close"
          onclick={() => {
            navigationOpen = false;
          }}
        >
          Close navigation ×
        </button>{/if}
      <WorkspaceSidebar
        {route}
        close={closeDrawer}
        hide={narrow
          ? null
          : () => {
              navigationOpen = false;
            }}
        {logout}
      />
    </div>
    {#if navigationOpen}<button
        class="navigation-scrim"
        aria-label="Close navigation"
        onclick={() => {
          navigationOpen = false;
        }}
      ></button>{/if}
  {/if}
  <div class="workspace-body" inert={navigationOpen && narrow}>
    {#if !navigationOpen && !loggedOut}<button
        class="nav-toggle"
        type="button"
        aria-label="Show navigation"
        aria-expanded="false"
        aria-controls="workspace-navigation"
        onclick={() => {
          navigationOpen = true;
        }}
      >
        <Icon name="sidebar" />
      </button>{/if}
    <main
      id="workspace-content"
      class:session-main={inSession}
      class:ledger-main={route.view === 'ledger' ||
        route.view === 'entry' ||
        route.view === 'documents' ||
        route.view === 'artifacts' ||
        route.view === 'artifact'}
      tabindex="-1"
    >
      <ProjectMath projectId={routeProject || null}>
        {#if loggedOut}
          <LoggedOut reason={ended ?? 'logout'} login={endedLogin} signOut={signOutAt} />
        {:else if route.view === 'projects'}
          <ProjectList />
        {:else if route.view === 'project'}
          {#key route.project}
            <ProjectView projectId={routeProject} />
          {/key}
        {:else if route.view === 'session'}
          {#key `${route.project}/${route.session}`}
            <SessionView projectId={routeProject} sessionId={routeSession} />
          {/key}
        {:else if route.view === 'files'}
          {#key `${route.project}/${route.session}/${route.run}`}
            <RunFilesView projectId={routeProject} sessionId={routeSession} run={route.run} />
          {/key}
        {:else if route.view === 'tree'}
          {#key `${route.project}/${route.session}`}
            <RunTreeView projectId={routeProject} sessionId={routeSession} />
          {/key}
        {:else if route.view === 'run'}
          {#key `${route.project}/${route.session}/${route.run}`}
            <RunEventsView projectId={routeProject} sessionId={routeSession} run={route.run} />
          {/key}
        {:else if route.view === 'review'}
          {#key `${route.project}/${route.session}/${route.review}`}
            <SessionView
              projectId={routeProject}
              sessionId={routeSession}
              reviewId={route.review}
            />
          {/key}
        {:else if route.view === 'agent'}
          {#key `${route.project}/${route.session}/${route.delegation}`}
            <SessionView
              projectId={routeProject}
              sessionId={routeSession}
              agentId={route.delegation}
            />
          {/key}
        {:else if route.view === 'finding'}
          {#key `${route.project}/${route.session}/${route.finding}`}
            <FindingView
              projectId={routeProject}
              sessionId={routeSession}
              findingId={route.finding}
            />
          {/key}
        {:else if route.view === 'document'}
          {#key `${route.project}/${route.document}/${route.revision}`}
            <DocumentView
              projectId={routeProject}
              documentId={route.document}
              revision={route.revision}
              block={route.block}
            />
          {/key}
        {:else if route.view === 'memory'}
          {#key route.project}
            <MemoryPage projectId={routeProject} />
          {/key}
        {:else if route.view === 'skills'}
          {#key route.project}
            <SkillsPage projectId={routeProject} />
          {/key}
        {:else if route.view === 'mcp'}
          {#key `${route.project}/${route.server ?? ''}`}
            <McpServices projectId={routeProject} server={route.server ?? null} />
          {/key}
        {:else if route.view === 'managed'}
          <ManagedPage server={route.server ?? null} />
        {:else if route.view === 'monitor'}
          {#key route.project}
            <MonitorPage projectId={routeProject} />
          {/key}
        {:else if route.view === 'usage'}
          {#key route.project}
            <ProjectUsage projectId={routeProject} />
          {/key}
        {:else if route.view === 'session_usage'}
          {#key `${route.project}/${route.session}`}
            <SessionView projectId={routeProject} sessionId={routeSession} openPanel="usage" />
          {/key}
        {:else if route.view === 'documents'}
          {#key route.project}
            <DocumentsPage projectId={routeProject} />
          {/key}
        {:else if route.view === 'artifacts'}
          {#key route.project}
            <ArtifactsPage projectId={routeProject} />
          {/key}
        {:else if route.view === 'settings'}
          {#key route.project}
            <SettingsPage projectId={routeProject} />
          {/key}
        {:else if route.view === 'message'}
          {#key `${route.project}/${route.message}`}
            <MessageView projectId={routeProject} messageId={route.message} />
          {/key}
        {:else if route.view === 'ledger' || route.view === 'entry'}
          {#key route.project}
            <LedgerBoard
              projectId={routeProject}
              entryName={route.view === 'entry' ? route.entry : null}
              revision={route.view === 'entry' ? route.revision : null}
            />
          {/key}
        {:else if route.view === 'issues'}
          {#key route.project}
            <IssueList projectId={routeProject} />
          {/key}
        {:else if route.view === 'categories'}
          {#key route.project}
            <FrontierList projectId={routeProject} />
          {/key}
        {:else if route.view === 'frontier'}
          {#key `${route.project}/${route.category}`}
            <FrontierView projectId={routeProject} category={route.category} />
          {/key}
        {:else if route.view === 'artifact'}
          {#key `${route.project}/${route.artifact}`}
            <ArtifactRevisionView
              projectId={routeProject}
              artifactId={route.artifact}
              revision={route.revision}
            />
          {/key}
        {:else if route.view === 'pdf'}
          {#key `${route.project}/${route.artifact}/${route.revision}/${route.sha256}/${route.page}`}
            <PdfView
              projectId={routeProject}
              artifactId={route.artifact}
              revision={route.revision}
              sha256={route.sha256}
              page={route.page}
            />
          {/key}
        {:else if route.view === 'history'}
          {#key `${route.project}/${route.document}`}
            <HistoryView projectId={routeProject} documentId={route.document} />
          {/key}
        {:else}
          <p>There is nothing at this address. <a href="#/">See the projects.</a></p>
        {/if}
      </ProjectMath>
    </main>
  </div>
</div>
