<script lang="ts">
  // Connect Azure, in the shape Google Cloud has and with no secret. An admin
  // registers an app in Microsoft Entra, adds a federated credential that trusts
  // the room's identity (the issuer, subject and audience the permission service
  // reports, shown here to copy), and assigns the app Reader on a management
  // group, whose subscriptions are then picked, or on one subscription. The sheet
  // gives the steps for the portal or as `az` commands, then the form: the
  // directory (tenant) ID, the application (client) ID, and the management group
  // or the subscription. Nothing is saved until Azure agrees.
  import { createQuery, keepPreviousData } from "@tanstack/svelte-query";
  import { adminAzureSetupQuery } from "../../lib/queries";

  let {
    mode = $bindable("parent"),
    tenantId = $bindable(""),
    clientId = $bindable(""),
    managementGroup = $bindable(""),
    subscription = $bindable(""),
  }: {
    mode?: "parent" | "subscription";
    tenantId?: string;
    clientId?: string;
    managementGroup?: string;
    subscription?: string;
  } = $props();

  // The commands name the management group or the subscription once its ID reads whole;
  // a half-typed one keeps the placeholder rather than a fetch per key.
  const GUID = "[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}";
  const GROUP = "[A-Za-z0-9_\\(\\)\\-]([A-Za-z0-9_\\(\\).\\-]{0,88}[A-Za-z0-9_\\(\\)\\-])?";
  const typed = $derived(mode === "parent" ? managementGroup.trim() : subscription.trim());
  const target = $derived(new RegExp(`^${mode === "parent" ? GROUP : GUID}$`).test(typed) ? typed : "");
  const setup = createQuery(() => ({
    ...adminAzureSetupQuery({ mode, target: target || undefined }),
    placeholderData: keepPreviousData,
  }));

  const SCOPES: { id: "parent" | "subscription"; name: string; what: string }[] = [
    { id: "parent", name: "A management group", what: "Granted once. You then pick which of the subscriptions under it to connect." },
    { id: "subscription", name: "A subscription", what: "One subscription and the resources in it." },
  ];
  type Method = "Azure portal" | "az CLI";
  const METHODS: { id: Method; what: string }[] = [
    { id: "Azure portal", what: "The steps to follow by hand." },
    { id: "az CLI", what: "Commands to run as someone who may register apps and assign roles." },
  ];
  let method = $state<Method>("Azure portal");
  let copied = $state<string | null>(null);
  const where = $derived(mode === "parent" ? "management group" : "subscription");
  // The room's own sentence on why it has no identity to show, as a sentence.
  const whyNot = $derived.by(() => {
    const note = (setup.data?.identity_note ?? "").trim();
    return note ? `${note[0].toUpperCase()}${note.slice(1)}${/[.!?]$/.test(note) ? "" : "."}` : "";
  });

  async function copy(label: string, text: string): Promise<void> {
    try {
      await navigator.clipboard.writeText(text);
      copied = label;
      setTimeout(() => (copied = null), 1500);
    } catch {
      copied = null;
    }
  }
</script>

{#snippet fact(label: string, value: string)}
  <div>
    <dt>{label}</dt>
    <dd><code>{value}</code></dd>
    <button type="button" class="fact__copy" aria-label={`Copy the ${label.toLowerCase()}`} onclick={() => copy(label, value)}>{copied === label ? "Copied" : "Copy"}</button>
  </div>
{/snippet}

<div class="sheet">
  <div class="scopes" role="radiogroup" aria-label="What to connect">
    {#each SCOPES as sc (sc.id)}
      <button type="button" role="radio" class="choice" aria-checked={mode === sc.id} onclick={() => (mode = sc.id)}>
        <span class="choice__name">{sc.name}</span>
        <span class="choice__what">{sc.what}</span>
      </button>
    {/each}
  </div>

  {#if setup.isPending}
    <p class="hint">Reading the room's identity…</p>
  {:else if setup.isError || !setup.data}
    <p class="hint fail">Could not read the set-up details just now.</p>
  {:else}
    {@const s = setup.data}
    <p class="step__text">
      Read only: the configuration and settings of resources, never the data a service holds.
      No secret is stored. An app registration you make in Microsoft Entra trusts this room's identity.
    </p>

    <div class="methods" role="radiogroup" aria-label="How you set it up">
      {#each METHODS as m (m.id)}
        <button type="button" role="radio" class="choice" aria-checked={method === m.id} onclick={() => (method = m.id)}>
          <span class="choice__name">{m.id}</span>
          <span class="choice__what">{m.what}</span>
        </button>
      {/each}
    </div>

    <section class="block">
      <h3 class="step__title">In Azure, once</h3>
      {#if !s.identity}
        <p class="hint fail">{whyNot}</p>
      {:else if method === "Azure portal"}
        <ol class="steps">
          <li>In Microsoft Entra ID, under App registrations, register an app: single tenant, no client secret.</li>
          <li>On the app, open Certificates &amp; secrets, Federated credentials, Add credential. Choose Other issuer, give it any name, and enter these three values.</li>
        </ol>
        <dl class="facts">
          {@render fact("Issuer", s.identity.issuer)}
          {@render fact("Subject identifier", s.identity.subject)}
          {@render fact("Audience", s.identity.audience)}
        </dl>
        <ol class="steps" start="3">
          <li>On the {where}, open Access control (IAM), Add role assignment. Choose {s.role} and assign it to the app.</li>
          <li>Wait a few minutes, then connect.</li>
        </ol>
      {:else}
        <div class="code">
          <pre>{s.az}</pre>
          <button type="button" class="code__copy" onclick={() => copy("az", s.az)}>{copied === "az" ? "Copied" : "Copy commands"}</button>
        </div>
        <p class="hint">{#if !s.target}The {where} ID fills in as you type it below. {/if}Run them, wait a few minutes, then connect.</p>
      {/if}
    </section>

    <label class="field">
      <span>Directory (tenant) ID</span>
      <input id="integration-tenant_id" type="text" bind:value={tenantId} autocomplete="off" spellcheck="false" placeholder="00000000-0000-0000-0000-000000000000" pattern={GUID} required />
    </label>
    <label class="field">
      <span>Application (client) ID</span>
      <input id="integration-client_id" type="text" bind:value={clientId} autocomplete="off" spellcheck="false" placeholder="00000000-0000-0000-0000-000000000000" pattern={GUID} required />
    </label>
    <p class="hint">Both are on the app registration's Overview page.</p>
    {#if mode === "parent"}
      <label class="field">
        <span>Management group ID</span>
        <input id="integration-parent_resource" type="text" bind:value={managementGroup} autocomplete="off" spellcheck="false" placeholder="example-platform" pattern={GROUP} required />
      </label>
      <p class="hint">The ID, not the display name. Connect lists the subscriptions under it, and you tick the ones to connect.</p>
    {:else}
      <label class="field">
        <span>Subscription ID</span>
        <input id="integration-subscription" type="text" bind:value={subscription} autocomplete="off" spellcheck="false" placeholder="00000000-0000-0000-0000-000000000000" pattern={GUID} required />
      </label>
    {/if}
    <p class="hint">
      {#if s.checked}
        Connect asks the permission service to sign in as the app and read the {where}. Nothing is saved until Azure agrees.
        A new federated credential can take a few minutes to work.
      {:else}
        Azure connects through the permission service; turn Access on first.
      {/if}
    </p>
  {/if}
</div>

<style>
  .sheet { display: flex; flex-direction: column; gap: var(--space-md); margin-top: var(--space-md); }
  .block { display: flex; flex-direction: column; gap: var(--space-sm); }
  .scopes, .methods { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: var(--space-sm); }
  .choice {
    display: flex;
    flex-direction: column;
    gap: 2px;
    padding: var(--space-sm) var(--space-md);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: none;
    color: var(--ink);
    font: inherit;
    text-align: left;
    cursor: pointer;
  }
  .choice[aria-checked="true"] { border-color: var(--ink); box-shadow: inset 0 0 0 1px var(--ink); }
  .choice__name { font-weight: 600; }
  .choice__what { color: var(--ink); font-size: 0.85rem; }
  .step__title { margin: 0; font-size: 1rem; line-height: 1.5rem; color: var(--ink); }
  .step__text { margin: 0; color: var(--ink); line-height: 1.5; }
  .hint { margin: 0; color: var(--ink); font-size: 0.9rem; line-height: 1.5; }
  .fail { color: var(--fail); }
  .steps { margin: 0; padding-left: 1.25rem; color: var(--ink); line-height: 1.5; display: flex; flex-direction: column; gap: var(--space-2xs); }

  .facts {
    display: grid;
    grid-template-columns: max-content minmax(0, 1fr) max-content;
    align-items: center;
    gap: var(--space-xs) var(--space-md);
    margin: 0;
    padding: var(--space-sm) var(--space-md);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
  }
  .facts div { display: contents; }
  .facts dt { color: var(--ink); font-size: 0.9rem; font-weight: 600; }
  .facts dd { margin: 0; color: var(--ink); overflow-wrap: anywhere; }
  .facts code { font-size: 0.85rem; }
  .fact__copy {
    padding: 0.15rem var(--space-xs);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: none;
    color: var(--ink);
    font: inherit;
    font-size: 0.8rem;
    cursor: pointer;
  }
  .fact__copy:hover { border-color: var(--ink); }

  .code { position: relative; }
  .code pre {
    margin: 0;
    padding: var(--space-md);
    padding-right: var(--space-md);
    overflow: auto;
    max-height: 32rem;
    border-radius: var(--radius-sm);
    background: var(--ink);
    color: var(--bg);
    font-family: var(--font-mono);
    font-size: 0.8rem;
    line-height: 1.5;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
  .code__copy {
    position: absolute;
    top: var(--space-xs);
    right: var(--space-xs);
    padding: 0.2rem var(--space-xs);
    border: 1px solid color-mix(in srgb, var(--bg) 35%, transparent);
    border-radius: var(--radius-sm);
    background: color-mix(in srgb, var(--bg) 12%, transparent);
    color: var(--bg);
    font: inherit;
    font-size: 0.8rem;
    cursor: pointer;
  }
  .code__copy:hover { background: color-mix(in srgb, var(--bg) 24%, transparent); }
</style>
