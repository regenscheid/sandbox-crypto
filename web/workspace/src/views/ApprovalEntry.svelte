<!-- SPDX-License-Identifier: MIT -->
<!-- What approves a server left out of a project (docs/specs/managed-connectors-and-
     skills.md, MC-16): the policy entry it needs, as YAML, the policy revision in force it
     was compared with, and the operator's command, each to copy. The app runs nothing:
     approving is the operator's (MC-12). -->
<script lang="ts">
  import type { JsonValue } from '../lib/api-types';
  import { entryYaml } from '../lib/managed';
  import { visible } from '../lib/text';

  let {
    entry = null,
    compared = null,
    command = null,
  }: {
    entry?: Record<string, JsonValue> | null;
    compared?: string | null;
    command?: string | null;
  } = $props();
  let copied = $state<string | null>(null);
  const yaml = $derived(entry ? entryYaml(entry) : null);

  async function copy(what: string, text: string) {
    try {
      await navigator.clipboard.writeText(text);
      copied = what;
    } catch {
      copied = null;
    }
  }
</script>

<div class="approval-entry">
  {#if yaml}
    <span class="eyebrow">The policy entry the project's next policy revision needs</span>
    <div class="copyable">
      <pre>{visible(yaml)}</pre>
      <button type="button" onclick={() => void copy('entry', yaml)}>
        {copied === 'entry' ? 'Copied' : 'Copy'}
      </button>
    </div>
    {#if compared}<p class="muted">
        Compared with the policy revision in force, <code>{visible(compared)}</code>.
      </p>{/if}
  {/if}
  {#if command}
    <span class="eyebrow">The operator's command</span>
    <div class="copyable">
      <pre>{visible(command)}</pre>
      <button type="button" onclick={() => void copy('command', command)}>
        {copied === 'command' ? 'Copied' : 'Copy'}
      </button>
    </div>
  {:else if yaml}
    <p class="muted">
      The deployment names no command form: the operator stores the revision with
      <code>sandbox-science-worker policy add --project</code>.
    </p>
  {/if}
</div>

<style>
  .approval-entry {
    margin: 6px 0 4px;
  }
  .approval-entry p {
    margin: 2px 0 6px;
  }
</style>
