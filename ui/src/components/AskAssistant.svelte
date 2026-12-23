<script lang="ts">
  // How access beyond read only is asked for through a person's own
  // assistant (write access, or a read the Access tab's choice does not
  // cover), as three short steps and one sentence to paste. Nothing is asked for from here:
  // the assistant, connected to this room, lists what the connection can be
  // asked to allow, narrows it with the person, and files the request, which
  // a reviewer decides. The sentence names the agent and the vendor so the
  // person types nothing; the assistant asks for the rest.
  import { formatHash } from "../lib/router.svelte";

  let {
    agentName,
    vendor,
  }: {
    agentName: string;
    /** The vendor's name as the page says it: "Google Cloud". */
    vendor: string;
  } = $props();

  /** The guide section that says how a person's assistant connects. */
  const ASSISTANT_SECTION = "from-your-own-assistant";

  const ask = $derived(
    `Use the kobo tools to request access for the agent ${agentName} on ${vendor}, beyond its read-only access. ` +
      "Ask me what it needs to read or change and where, then file the narrowest request for review.",
  );

  let copied = $state(false);
  async function copy(): Promise<void> {
    try {
      await navigator.clipboard.writeText(ask);
      copied = true;
      setTimeout(() => (copied = false), 1500);
    } catch {
      copied = false;
    }
  }
</script>

<ol class="ask">
  <li class="ask__step">
    <span class="ask__n" aria-hidden="true">1</span>
    <span class="ask__body">
      <span>Connect your assistant to this room. <a href={formatHash({ page: "getting-started", section: ASSISTANT_SECTION })}>How to connect</a></span>
    </span>
  </li>
  <li class="ask__step">
    <span class="ask__n" aria-hidden="true">2</span>
    <span class="ask__body">
      Paste this into it.
      <span class="ask__say">
        <span class="ask__words">{ask}</span>
        <button type="button" class="btn ask__copy" onclick={copy}>{copied ? "Copied" : "Copy"}</button>
      </span>
    </span>
  </li>
  <li class="ask__step">
    <span class="ask__n" aria-hidden="true">3</span>
    <span class="ask__body">A reviewer approves it. It then shows here.</span>
  </li>
</ol>

<style>
  .ask { display: flex; flex-direction: column; gap: var(--space-xs); margin: 0; padding: 0; max-width: 52rem; list-style: none; }
  .ask__step { display: grid; grid-template-columns: 1.4rem minmax(0, 1fr); align-items: baseline; column-gap: var(--space-sm); color: var(--ink); font-size: 0.9rem; line-height: 1.5; }
  .ask__n { display: inline-flex; width: 1.4rem; height: 1.4rem; align-items: center; justify-content: center; border: 1px solid var(--ink); border-radius: 50%; color: var(--ink); font-size: 0.75rem; font-weight: 600; line-height: 1; }
  .ask__body { display: flex; min-width: 0; flex-direction: column; gap: var(--space-2xs); }
  .ask__say { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: start; column-gap: var(--space-sm); padding: var(--space-xs) var(--space-sm); border: 1px solid var(--border); border-radius: var(--radius-sm); background: var(--accent-soft); }
  .ask__words { color: var(--ink); font-size: 0.875rem; line-height: 1.5; overflow-wrap: anywhere; }
  .ask__copy { font-size: 0.8rem; }
</style>
