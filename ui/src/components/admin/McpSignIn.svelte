<script lang="ts">
  // How an MCP server signs the room in (kobo#616). The app behind the server issues a
  // short token for one agent at a time, trusting the room's signed identity (no secret
  // anywhere) or a client id and secret the permission service keeps; or every agent
  // shares one fixed token, as before. With the first way picked the sheet shows what the
  // admin hands the app's owner for their trust rule: the issuer and subject the
  // permission service signs in as, the audience, and the server a token is for. A room
  // with no signed identity is told so and offered the client id and secret instead.
  import { createQuery } from "@tanstack/svelte-query";
  import { adminMcpSetupQuery } from "../../lib/queries";
  import { MCP_SIGN_INS, type McpSignIn } from "../../lib/admin/catalog";

  let {
    signIn = $bindable("identity"),
    tokenUrl = "",
    address = "",
  }: {
    signIn?: McpSignIn;
    /** The token address typed so far: the audience, unless the room has a fixed one. */
    tokenUrl?: string;
    /** The server address typed so far: tokens are for it with /mcp on the end. */
    address?: string;
  } = $props();

  const setup = createQuery(() => adminMcpSetupQuery());
  const identity = $derived(setup.data?.identity ?? null);
  const noIdentity = $derived(setup.data !== undefined && identity === null);
  $effect(() => {
    if (noIdentity && signIn === "identity") signIn = "client_secret";
  });
  // The room's own sentence on why the first way is not offered, as a sentence.
  const whyNot = $derived.by(() => {
    const note = (setup.data?.identity_note ?? "").trim();
    return note ? `${note[0].toUpperCase()}${note.slice(1)}${/[.!?]$/.test(note) ? "" : "."}` : "";
  });

  const audience = $derived(identity?.audience || tokenUrl.trim() || "the token address you give below");
  const server = $derived(address.trim().replace(/\/+$/, "").replace(/\/mcp$/, ""));
  const resource = $derived(server ? `${server}/mcp` : "the server address you give below, with /mcp on the end");
  const minutes = $derived(Math.round((setup.data?.token_seconds ?? 900) / 60));
  const handOver = $derived(
    identity ? `Issuer: ${identity.issuer}\nSubject: ${identity.subject}\nAudience: ${audience}\nTokens are for: ${resource}` : "",
  );

  let copied = $state(false);
  async function copy(): Promise<void> {
    try {
      await navigator.clipboard.writeText(handOver);
      copied = true;
      setTimeout(() => (copied = false), 1500);
    } catch {
      copied = false;
    }
  }
</script>

<fieldset class="field">
  <legend>How the room signs in</legend>
  {#each MCP_SIGN_INS as k (k.id)}
    <label><input type="radio" name="mcp_sign_in" value={k.id} bind:group={signIn} disabled={k.id === "identity" && noIdentity} /> {k.label}</label>
  {/each}
</fieldset>
{#if noIdentity && signIn !== "token" && whyNot}
  <p class="say">{whyNot} The permission service keeps the secret.</p>
{/if}
{#if signIn === "identity"}
  {#if setup.isPending}
    <p class="say">Reading the room's identity…</p>
  {:else if setup.isError}
    <p class="say fail">Could not read the room's identity just now.</p>
  {:else if identity}
    <div class="hand">
      <p class="say">Give the app's owner these four for the rule that trusts this room. The app issues a token only to a caller that matches all of them, and no token lasts longer than {minutes} minutes.</p>
      <dl class="facts">
        <div><dt>Issuer</dt><dd><code>{identity.issuer}</code></dd></div>
        <div><dt>Subject</dt><dd><code>{identity.subject}</code>{#if identity.email} <span class="also">({identity.email})</span>{/if}</dd></div>
        <div><dt>Audience</dt><dd><code>{audience}</code></dd></div>
        <div><dt>Tokens are for</dt><dd><code>{resource}</code></dd></div>
      </dl>
      <div class="hand__foot">
        <button type="button" class="btn" onclick={copy}>{copied ? "Copied" : "Copy for the app's owner"}</button>
        <a href="#/getting-started/custom-app-mcp-access" target="_blank" rel="noreferrer">What the app has to offer</a>
      </div>
    </div>
  {/if}
{/if}

<style>
  .say { margin: 0; color: var(--ink); font-size: 0.9rem; line-height: 1.5; }
  .fail { color: var(--fail); }
  .hand { display: flex; flex-direction: column; gap: var(--space-sm); padding: var(--space-sm) var(--space-md); border: 1px solid var(--border); border-radius: var(--radius-sm); }
  .hand__foot { display: flex; align-items: center; gap: var(--space-md); font-size: 0.9rem; }
  .facts { display: grid; grid-template-columns: max-content 1fr; gap: var(--space-2xs) var(--space-md); margin: 0; }
  .facts div { display: contents; }
  .facts dt { color: var(--ink); font-size: 0.9rem; font-weight: 600; }
  .facts dd { margin: 0; color: var(--ink); overflow-wrap: anywhere; }
  .facts code { font-size: 0.85rem; }
  .also { color: var(--ink); font-size: 0.85rem; }
</style>
