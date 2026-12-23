<script lang="ts">
  // Connect AWS. Pick how you create roles first; the sheet then shows only
  // that method (#276). An organization is one hub role in its management
  // account, trusting the room's identity (the permission service's, which
  // mints the hour-long leases), plus one spoke template every member account
  // gets with the organization's one external id; accounts that carry the
  // role register themselves (#275). A flat role is the pre-organization
  // shape, now also the way one account is connected on its own. The admin
  // pastes the role's ARN and the room checks it with AWS before saving.
  // An account (a flat role or a member account) may also serve the room's
  // Bedrock models (kobo#390): tick the box, pick the region, and the role's
  // snippets carry the Bedrock permissions block; the trust is unchanged.
  // The member role is one standard: it reads broadly and the room narrows
  // every session, and it carries one policy for changes. Two choices shape
  // the snippets and nothing else: the switch Allow approved changes (on
  // unless turned off) and the short list of services a change may touch.
  // Neither is saved by the room; the owner applies what the snippets say.
  import { createQuery } from "@tanstack/svelte-query";
  import type { AdminAwsSetup } from "../../lib/api";
  import { adminAwsSetupQuery } from "../../lib/queries";
  import OnOffSwitch from "../OnOffSwitch.svelte";

  let {
    roleArn = $bindable(""),
    mode = $bindable("role"),
    useBedrock = $bindable(false),
    bedrockRegion = $bindable("us-east-1"),
    pickShape = false,
    integration = "aws",
    parent = null,
    accountId = null,
  }: {
    roleArn?: string;
    mode?: "role" | "org" | "account" | "models";
    useBedrock?: boolean;
    bedrockRegion?: string;
    /** Offer the choice between an organization and one account at the top. */
    pickShape?: boolean;
    integration?: string;
    parent?: string | null;
    accountId?: string | null;
  } = $props();

  const ALL_PACKS = ["logs", "security-audit", "cost"];
  const bedrockHere = $derived(mode !== "org");
  let allowChanges = $state(true);
  // The services a change may touch. Null is the standard list, as the page reports it.
  let services = $state<string[] | null>(null);
  let adding = $state("");
  let serviceError = $state<string | null>(null);
  const setup = createQuery(() => ({
    ...adminAwsSetupQuery({
      packs: ALL_PACKS, mode, integration, parent: parent ?? undefined, account_id: accountId ?? undefined,
      bedrock: bedrockHere && useBedrock, changes: allowChanges, services,
    }),
    enabled: mode !== "account" || Boolean(parent && accountId),
    // A choice on the sheet reads the page again; the sheet stays up meanwhile. Another shape starts clean.
    placeholderData: (shown: AdminAwsSetup | undefined) => (shown && shown.mode === mode ? shown : undefined),
  }));

  // A service is the prefix AWS writes its actions with. The names people say, for the usual ones.
  const SERVICE_NAMES: Record<string, string> = {
    route53: "Route 53", ecs: "ECS", ec2: "EC2", elasticloadbalancing: "Load balancers", autoscaling: "Auto Scaling",
    lambda: "Lambda", cloudwatch: "CloudWatch", logs: "CloudWatch Logs", events: "EventBridge", sns: "SNS", sqs: "SQS", s3: "S3",
    dynamodb: "DynamoDB", rds: "RDS", eks: "EKS", ecr: "ECR", cloudfront: "CloudFront", elasticache: "ElastiCache",
    states: "Step Functions", apigateway: "API Gateway",
  };
  const serviceName = (prefix: string): string => SERVICE_NAMES[prefix] ?? prefix;
  const SERVICE = /^[a-z0-9-]+$/;

  function addServices(listed: string[]): void {
    const asked = adding.split(/[\s,]+/).map((word) => word.toLowerCase()).filter(Boolean);
    if (asked.length === 0) return;
    const bad = asked.find((word) => !SERVICE.test(word));
    if (bad) {
      serviceError = `${bad} is not a service. Write its AWS prefix, such as dynamodb.`;
      return;
    }
    services = [...new Set([...listed, ...asked])];
    adding = "";
    serviceError = null;
  }

  function removeService(listed: string[], prefix: string): void {
    if (listed.length > 1) services = listed.filter((one) => one !== prefix);
  }

  // Enter in the field adds the service; it must never send the form the sheet sits in.
  function addOnEnter(event: KeyboardEvent, listed: string[]): void {
    if (event.key !== "Enter") return;
    event.preventDefault();
    addServices(listed);
  }

  const SHAPES: { id: "org" | "role" | "models"; name: string; what: string }[] = [
    { id: "org", name: "An organization", what: "Its management account's hub role, then every account under it." },
    { id: "role", name: "One account", what: "A role in one account the room assumes directly; it can serve Bedrock models too." },
    { id: "models", name: "Bedrock models only", what: "A role in one account that serves Bedrock models to the room; agents are granted nothing there." },
  ];
  // The models-only shape has the Bedrock tick implied: the role is for models and nothing else.
  const modelsOnly = $derived(mode === "models");
  $effect(() => {
    if (mode === "models") useBedrock = true;
  });

  type Method = "Terraform" | "CloudFormation" | "By hand";
  const METHODS: { id: Method; what: string }[] = [
    { id: "Terraform", what: "A module from the account's own pipeline." },
    { id: "CloudFormation", what: "A template, as a stack or a StackSet." },
    { id: "By hand", what: "Trust and permissions policies to paste into the console." },
  ];
  let method = $state<Method>("Terraform");
  let copied = $state<string | null>(null);

  async function copy(label: string, text: string): Promise<void> {
    try {
      await navigator.clipboard.writeText(text);
      copied = label;
      setTimeout(() => (copied = null), 1500);
    } catch {
      copied = null;
    }
  }

  const params = $derived(
    Object.entries(setup.data?.cloudformation.parameters ?? {}).map(([k, v]) => `${k} = ${v}`).join("\n"),
  );
</script>

{#snippet code(label: string, text: string, copyLabel = "Copy")}
  <div class="code">
    <pre>{text}</pre>
    <button type="button" class="code__copy" onclick={() => copy(label, text)}>{copied === label ? "Copied" : copyLabel}</button>
  </div>
{/snippet}

<!-- The one choice about changes, for the role agents use: the switch, then the short list. -->
{#snippet changesChoice(s: AdminAwsSetup)}
  {#if s.changes}
    {@const listed = services ?? s.changes.services}
    <div class="changes">
      <div class="changes__head">
        <span class="changes__name">Allow approved changes</span>
        <OnOffSwitch checked={allowChanges} label="Allow approved changes" onchange={(on) => (allowChanges = on)} />
      </div>
      {#if allowChanges}
        <p class="step__text">Each change still needs a reviewer. Services a change may touch:</p>
        <ul class="services" aria-label="Services a change may touch">
          {#each listed as prefix (prefix)}
            <li class="service">
              <span title={prefix}>{serviceName(prefix)}</span>
              <button type="button" class="service__remove" aria-label={`Remove ${serviceName(prefix)}`} disabled={listed.length <= 1} onclick={() => removeService(listed, prefix)}>×</button>
            </li>
          {/each}
        </ul>
        <div class="service-add">
          <input id="integration-change-service" type="text" bind:value={adding} aria-label="Add a service" autocomplete="off" spellcheck="false" placeholder="AWS prefix, such as dynamodb" oninput={() => (serviceError = null)} onkeydown={(event) => addOnEnter(event, listed)} />
          <button type="button" class="service-add__button" onclick={() => addServices(listed)}>Add service</button>
          {#if services !== null}
            <button type="button" class="service-add__button" onclick={() => { services = null; serviceError = null; }}>Standard list</button>
          {/if}
        </div>
        {#if serviceError}<p class="step__text fail" role="alert">{serviceError}</p>{/if}
      {:else}
        <p class="step__text">Off: the role only reads.</p>
      {/if}
    </div>
  {/if}
{/snippet}

<!-- A role made by hand: what to attach beside the trust policy, and the policy for changes to paste. -->
{#snippet byHand(s: AdminAwsSetup, roleName: string, where: string)}
  <p class="hint">
    A role named <code>{roleName}</code>{where} with this trust policy, <code>ReadOnlyAccess</code> and <code>SecurityAudit</code>{#if s.changes?.policy}, and a policy named <code>{s.changes.policy_name}</code> with the document below{/if}{#if s.bedrock_policy}, and this Bedrock policy{/if}.
  </p>
  {#if s.changes?.policy}
    {@render code("changes", s.changes.policy, "Copy policy for changes")}
  {/if}
{/snippet}

{#if pickShape && mode !== "account"}
  <div class="methods methods--shapes" role="radiogroup" aria-label="What you connect">
    {#each SHAPES as sh (sh.id)}
      <button type="button" role="radio" class="method" aria-checked={mode === sh.id} onclick={() => (mode = sh.id)}>
        <span class="method__name">{sh.name}</span>
        <span class="method__what">{sh.what}</span>
      </button>
    {/each}
  </div>
{/if}

{#if mode === "account" && !(parent && accountId)}
  <p class="hint">Pick the account first.</p>
{:else if setup.isPending}
  <p class="hint">Reading the room's identity…</p>
{:else if setup.isError || !setup.data}
  <p class="hint fail">Could not read the set-up details just now.</p>
{:else}
  {@const s = setup.data}
  <div class="sheet">
    {#if s.mode === "org"}
      <p class="step__text">
        One hub role in the management account: it assumes <code>{s.spoke_role_name}</code> in each member account,
        lists the accounts and reads the bill, nothing else. One spoke role in every member account, from one template
        with the organization's one external id. Accounts that carry the role connect themselves.
      </p>
    {:else if s.mode === "account"}
      <p class="step__text">
        The role in account <code>{s.account_id}</code> reads broadly; the room narrows every session. It trusts the
        organization's hub with the organization's external id.
      </p>
    {:else if s.mode === "models"}
      <p class="step__text">
        Models only: the role may call the account's Bedrock models for the room and nothing else. Agents are granted
        nothing in this account, so it is not offered on any agent's Access tab.
      </p>
    {:else}
      <p class="step__text">
        The role reads broadly; the room narrows every session.
        {#if s.principal === "access"}Agents are granted services under Permissions and borrow an hour of access.{/if}
        {#if useBedrock}The role may also call the account's Bedrock models, for the room alone.{/if}
      </p>
    {/if}

    {#if s.identity}
      <dl class="facts">
        <div><dt>Trusts</dt><dd><code>{s.identity.subject}</code>{#if s.identity.email}<span class="quiet"> ({s.identity.email})</span>{/if}</dd></div>
        {#if s.mode === "org"}<div><dt>External id</dt><dd><code>{s.external_id}</code></dd></div>{/if}
      </dl>
    {:else if s.mode === "account"}
      <dl class="facts">
        <div><dt>Trusts</dt><dd><code>{s.hub_role_arn}</code></dd></div>
        <div><dt>External id</dt><dd><code>{s.external_id}</code></dd></div>
      </dl>
    {:else if s.identity_note}
      <p class="hint fail">{s.identity_note}</p>
    {/if}

    {#if bedrockHere}
      {#if !modelsOnly}
        <label class="check">
          <input id="integration-models" type="checkbox" bind:checked={useBedrock} />
          <span>Use this account's Bedrock models in the room</span>
        </label>
      {/if}
      {#if useBedrock}
        <label class="field field--inset">
          <span>Region</span>
          <input id="integration-models_region" type="text" bind:value={bedrockRegion} autocomplete="off" spellcheck="false" placeholder={s.bedrock_default_region ?? "us-east-1"} pattern={"[a-z]{2}(-gov)?-[a-z]+-[0-9]"} />
        </label>
        <p class="hint hint--inset">The region the room calls Bedrock in, such as {s.bedrock_default_region ?? "us-east-1"}. The models the room's list names on AWS then appear under AWS when you pick a model.</p>
      {/if}
    {/if}

    {#if s.mode !== "org"}{@render changesChoice(s)}{/if}

    <div class="methods" role="radiogroup" aria-label="How you create roles">
      {#each METHODS as m (m.id)}
        <button type="button" role="radio" class="method" aria-checked={method === m.id} onclick={() => (method = m.id)}>
          <span class="method__name">{m.id}</span>
          <span class="method__what">{m.what}</span>
        </button>
      {/each}
    </div>

    <section class="block">
      <h3 class="step__title">{s.mode === "org" ? "In the management account" : "In the account"}</h3>
      {#if method === "Terraform"}
        {@render code("tf", s.terraform)}
        <p class="hint">Apply, then paste the <code>{s.mode === "org" ? "kobo_hub_role_arn" : "kobo_role_arn"}</code> output below.{#if s.bedrock_policy && s.mode !== "models"} The second resource is the Bedrock permissions on the same role.{/if}</p>
      {:else if method === "CloudFormation"}
        {#if s.mode === "models"}
          {@render code("bedrock", s.bedrock_policy ?? "", "Copy Bedrock policy")}
          <p class="hint">No template for a models-only role: create the role with the trust policy under By hand and this Bedrock policy.</p>
        {:else if s.mode === "org"}
          {@render code("perm", s.permissions_policy ?? "", "Copy permissions")}
          <p class="hint">No template for the hub yet: create the role with the trust policy under By hand and this permissions policy.</p>
        {:else}
          {@render code("cfn", s.cloudformation.template, "Copy template")}
          <pre class="params">{params}</pre>
          <p class="hint">Create a stack from the template with these parameters, then paste its <code>RoleArn</code> output below.</p>
          {#if s.bedrock_policy}
            {@render code("bedrock", s.bedrock_policy, "Copy Bedrock policy")}
            <p class="hint">The template does not know Bedrock: attach this policy to the role once the stack has created it.</p>
          {/if}
        {/if}
      {:else}
        {@render code("trust", s.trust_policy)}
        {#if s.mode === "org" && s.permissions_policy}
          {@render code("perm", s.permissions_policy, "Copy permissions")}
          <p class="hint">A role named <code>{s.role_name}</code> with this trust policy and this permissions policy.</p>
        {:else if s.mode === "models"}
          <p class="hint">A role named <code>{s.role_name}</code> with this trust policy and this Bedrock policy, nothing else.</p>
          {@render code("bedrock", s.bedrock_policy ?? "", "Copy Bedrock policy")}
        {:else}
          {@render byHand(s, s.role_name, "")}
          {#if s.bedrock_policy}
            {@render code("bedrock", s.bedrock_policy, "Copy Bedrock policy")}
          {/if}
        {/if}
      {/if}
    </section>

    {#if s.mode === "org"}
      <section class="block">
        <h3 class="step__title">In every member account, once</h3>
        <p class="step__text">Each member role reads broadly; the room narrows every session.</p>
        {@render changesChoice(s)}
        {#if method === "Terraform"}
          {@render code("spoke-tf", s.spoke_terraform ?? "")}
          <p class="hint">The same module in each account's pipeline. {#if !s.hub_role_arn}The hub ARN fills in after you connect; Check accounts then finds the accounts that have the role.{/if}</p>
        {:else if method === "CloudFormation"}
          {@render code("stackset", s.stackset ?? "", "Copy commands")}
          <p class="hint">One StackSet from the management account puts the role in every account. Template: the Copy template button above under the account method. {#if !s.hub_role_arn}The hub ARN fills in after you connect.{/if}</p>
        {:else}
          {@render code("spoke-trust", s.spoke_trust_policy ?? "")}
          {@render byHand(s, s.spoke_role_name ?? "", " in each account")}
        {/if}
      </section>
    {/if}

    <label class="field">
      <span>{s.mode === "org" ? "Hub role ARN" : "Role ARN"}</span>
      <input id="integration-role_arn" type="text" bind:value={roleArn} autocomplete="off" spellcheck="false" placeholder="arn:aws:iam::{s.mode === 'account' ? s.account_id : '123456789012'}:role/{s.role_name}" required />
    </label>
    <p class="hint">
      {#if s.mode === "account"}
        Connect asks the permission service to reach the role through the organization's hub once; nothing is saved until AWS agrees.
      {:else if s.checked}
        Connect asks {s.principal === "access" ? "the permission service" : "the gateway"} to assume the role once; nothing is saved until AWS agrees.{#if s.mode === "org"} Then its accounts are checked for the spoke role.{/if}{#if bedrockHere && useBedrock} Its Bedrock models in {bedrockRegion.trim() || s.bedrock_default_region || "us-east-1"} are then put on the room's model list and checked the first time an agent uses one.{/if}{#if modelsOnly} No agent is offered this account.{/if}
      {:else}
        The room cannot check the role with AWS from here; it is saved as given.
      {/if}
    </p>
  </div>
{/if}

<style>
  .sheet { display: flex; flex-direction: column; gap: var(--space-md); }
  .block { display: flex; flex-direction: column; gap: var(--space-sm); }
  .methods { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: var(--space-sm); }
  .methods--shapes { margin-bottom: var(--space-md); }
  .check { display: flex; align-items: center; gap: var(--space-sm); color: var(--ink); cursor: pointer; }
  .check input { margin: 0; }
  .field--inset { padding-left: var(--space-md); }
  .changes {
    display: flex;
    flex-direction: column;
    gap: var(--space-sm);
    padding: var(--space-sm) var(--space-md);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
  }
  .changes__head { display: flex; align-items: center; justify-content: space-between; gap: var(--space-md); }
  .changes__name { color: var(--ink); font-weight: 600; }
  .services { display: flex; flex-wrap: wrap; gap: var(--space-xs); margin: 0; padding: 0; list-style: none; }
  .service {
    display: inline-flex;
    align-items: center;
    gap: var(--space-2xs);
    padding: 0.1rem var(--space-xs);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    color: var(--ink);
    font-size: 0.875rem;
  }
  .service__remove {
    padding: 0 0.2rem;
    border: none;
    background: none;
    color: var(--ink);
    font: inherit;
    line-height: 1;
    cursor: pointer;
  }
  .service__remove:disabled { opacity: 0.35; cursor: default; }
  .service-add { display: flex; flex-wrap: wrap; align-items: center; gap: var(--space-xs); }
  .service-add input { flex: 1 1 12rem; min-width: 0; }
  .service-add__button {
    padding: 0.25rem var(--space-sm);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: none;
    color: var(--ink);
    font: inherit;
    font-size: 0.875rem;
    cursor: pointer;
  }
  .hint--inset { padding-left: var(--space-md); }
  .method {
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
  .method[aria-checked="true"] { border-color: var(--ink); box-shadow: inset 0 0 0 1px var(--ink); }
  .method__name { font-weight: 600; }
  .method__what { color: var(--ink); font-size: 0.85rem; }
  .params {
    margin: 0;
    padding: var(--space-sm) var(--space-md);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    font-family: var(--font-mono);
    font-size: 0.8rem;
    white-space: pre-wrap;
  }
  .quiet { color: var(--muted); }
  .step__title { margin: 0; font-size: 1rem; line-height: 1.5rem; color: var(--ink); }
  .step__text { margin: 0; color: var(--ink); line-height: 1.5; }
  .hint { margin: 0; color: var(--ink); font-size: 0.9rem; }
  .fail { color: var(--fail); }


  .facts { display: grid; grid-template-columns: max-content 1fr; gap: var(--space-2xs) var(--space-md); margin: 0; }
  .facts div { display: contents; }
  .facts dt { color: var(--muted); font-size: 0.9rem; }
  .facts dd { margin: 0; color: var(--ink); }
  .facts code { font-size: 0.9rem; }


  .code { position: relative; }
  .code pre {
    margin: 0;
    padding: var(--space-md);
    padding-right: 5.5rem;
    overflow: auto;
    max-height: 18rem;
    border-radius: var(--radius-sm);
    background: var(--ink);
    color: var(--bg);
    font-family: var(--font-mono);
    font-size: 0.8rem;
    line-height: 1.5;
    white-space: pre-wrap;
    word-break: break-all;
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
