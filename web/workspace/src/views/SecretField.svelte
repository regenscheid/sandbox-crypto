<!-- SPDX-License-Identifier: MIT -->
<!-- One credential value's field (docs/specs/managed-connectors-and-skills.md, MC-19,
     MC-22): masked as it is typed where the browser masks text (`-webkit-text-security`),
     but no password field, and placed in no form, so that neither the browser nor a
     password manager offers to keep it (each ignores `autocomplete="off"` on a password
     field); the attributes the common password managers read say the same. A value of any
     length is taken as pasted, never cut: the sealing refuses one past its bound, naming
     its key. Where a browser does not mask text, the value shows as it is typed. -->
<script lang="ts">
  let {
    value = $bindable(),
    onenter = () => {},
    label = null,
  }: {
    value?: string;
    /** Enter in the field: the form's submission, as in a field of the form. */
    onenter?: () => void;
    label?: string | null;
  } = $props();
</script>

<input
  class="secret-field"
  type="text"
  inputmode="text"
  autocomplete="off"
  autocapitalize="off"
  autocorrect="off"
  spellcheck="false"
  data-1p-ignore
  data-lpignore="true"
  data-bwignore
  data-form-type="other"
  aria-label={label ?? undefined}
  bind:value
  onkeydown={(event) => {
    if (event.key === 'Enter') {
      event.preventDefault();
      onenter();
    }
  }}
/>
