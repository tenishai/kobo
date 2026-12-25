<script lang="ts">
  // What agents reach out to. With the permission service on, a cloud is an
  // organization row (its hub role) with the accounts connected under it, or a
  // Google Cloud organization with its projects under it, or one project (kobo#390,
  // kobo#405), or an Azure management group with its subscriptions under it, or one
  // subscription, and a service vendor is one connection; agents are granted permissions per account,
  // project or connection under Permissions. Without it, a row is one credential
  // served through the gateway with a lane per agent under Connections.
  import { untrack } from "svelte";
  import { createMutation, createQuery, useQueryClient } from "@tanstack/svelte-query";
  import Modal from "../Modal.svelte";
  import VendorMark from "../VendorMark.svelte";
  import AwsConnect from "./AwsConnect.svelte";
  import ConnectAzureSheet from "./ConnectAzureSheet.svelte";
  import ConnectGoogleCloudSheet from "./ConnectGoogleCloudSheet.svelte";
  import OrgUnitPicker from "./OrgUnitPicker.svelte";
  import McpGroups from "./McpGroups.svelte";
  import McpSignIn from "./McpSignIn.svelte";
  import {
    errorMessage,
    type AdminIntegration,
    type OrgAccountsCheck,
    type SelfHostedModel,
    type WriteWay,
  } from "../../lib/api";
  import { toast } from "../../lib/toast.svelte";
  import {
    adminIntegrationsQuery,
    adminMcpVendorsQuery,
    checkOrgAccountsMutation,
    checkSelfHostedModelsMutation,
    connectAdminIntegrationMutation,
    disconnectAdminIntegrationMutation,
    setGcpChangeAccountMutation,
    setIntegrationWriteAccessMutation,
  } from "../../lib/queries";
  import { AMPLITUDE_AUTH, AMPLITUDE_REGIONS, FASTLY_AUTH, MCP_SERVER, MCP_SERVER_AUTH, MCP_SIGN_INS, type McpSignIn as McpSignInKind, OTHER, ROOM_VENDORS, SELF_HOSTED, SELF_HOSTED_AUTH, SELF_HOSTED_SUMMARY, WIZ_AUTH, catalogFor, tileId, vendorEntry, type CatalogEntry, ATLASSIAN_KINDS, type AtlassianKind, type CatalogField } from "../../lib/admin/catalog";
  import { whenDay } from "../../lib/time";

  // `accessOn`: the permission service is on, so Datadog connects as a service account
  // the service mints scoped keys from (kobo#322) rather than a key pair for the gateway.
  let { item = null, accessOn = false }: { item?: string | null; accessOn?: boolean } = $props();
  // Vendors the room lists by name (`kobo_api.mcp_vendors`): each is an MCP server whose
  // address the room knows, so its tile asks for the key alone. The permission service
  // keeps the key, so they are offered only with it on.
  const vendors = createQuery(() => adminMcpVendorsQuery(accessOn));
  const queryClient = useQueryClient();
  const integrations = createQuery(() => (adminIntegrationsQuery()));
  const listed = $derived(accessOn ? (vendors.data ?? []).map(vendorEntry) : []);
  // What Add integration offers. A room whose tool gateway reaches every vendor through the
  // permission service says so (`gateway_credentials: false`), and the kinds only a gateway
  // holds the credential for are left out: nothing there could serve one. `known` is every
  // kind, so a row the room already holds still opens its form on Replace.
  const catalog = $derived([...catalogFor(accessOn, integrations.data?.gateway_credentials !== false), ...listed]);
  // The vendors whose write access is only asked for one change at a time: their
  // sheet offers no "read and write", and the room decides what the connection allows.
  const writeByRequest = $derived(integrations.data?.write_by_request ?? []);
  // Whether a Google Cloud project can be asked for a change: it may then name the
  // service account its approved changes run as, at connect and under Edit on its row.
  const gcpChanges = $derived(integrations.data?.gcp_changes === true);
  const takesChangeAccount = (i: AdminIntegration): boolean =>
    gcpChanges && i.vendor === "gcp" && i.spec.kind === "account" && !i.spec.models_only && i.spec.source !== "access";
  const changeAccount = createMutation(() => (setGcpChangeAccountMutation(queryClient)));
  // How write access is asked for on a connection: on the agent's Access tab, or through
  // an assistant, one change at a time. The room sends the setting only for a connection
  // that has something to choose (`write_access` on the row); it sits under Edit. An
  // organization has it for every account under it, and an account may say otherwise.
  const writeAccess = createMutation(() => (setIntegrationWriteAccessMutation(queryClient)));
  const WRITE_WAYS: { value: WriteWay; label: string; help: string }[] = [
    {
      value: "choice",
      label: "On the agent's Access tab",
      help: "Its write permissions are listed there to request. A narrower change can still be requested through an assistant.",
    },
    {
      value: "assistant",
      label: "Through an assistant, one change at a time",
      help: "No write permission is listed. Each change is requested for exactly what it is for.",
    },
  ];
  const writeWords = (way: WriteWay): string => (way === "assistant" ? "through an assistant" : "on the agent's Access tab");
  /** The same on a row, in fewer words. */
  const writeLine = (way: WriteWay): string => `Write access: ${way === "assistant" ? "through an assistant" : "on the Access tab"}`;
  const hasEdit = (i: AdminIntegration): boolean => takesChangeAccount(i) || Boolean(i.write_access);
  let editing = $state<AdminIntegration | null>(null);
  let editAccount = $state("");
  let editWrite = $state<WriteWay>("choice");
  let editError = $state<string | null>(null);
  const saving = $derived(changeAccount.isPending || writeAccess.isPending);
  function openEdit(row: AdminIntegration): void {
    editing = row;
    editAccount = row.spec.change_service_account ?? "";
    editWrite = row.write_access?.by ?? "choice";
    editError = null;
  }
  /** Save what changed under Edit: the service account for changes, how write
   * access is asked for, or both, each by its own route. */
  async function submitEdit(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    if (!editing) return;
    editError = null;
    const row = editing;
    const account = editAccount.trim();
    const said: string[] = [];
    try {
      if (takesChangeAccount(row) && account !== (row.spec.change_service_account ?? "")) {
        await changeAccount.mutateAsync({ id: row.id, serviceAccount: account });
        said.push(account ? `Approved changes run as ${account}.` : "No service account for changes is named.");
      }
      if (row.write_access && editWrite !== row.write_access.by) {
        // The default (the organization's, else the vendor's) is followed, never pinned: null says so.
        await writeAccess.mutateAsync({ id: row.id, write: editWrite === row.write_access.default ? null : editWrite });
        said.push(`Write access is asked for ${writeWords(editWrite)}.`);
      }
      if (said.length > 0) toast.success(`${row.name} saved`, said.join(" "));
      editing = null;
    } catch (err: unknown) {
      editError = errorMessage(err, "Could not save. Try again.");
    }
  }
  const known = $derived([...catalogFor(accessOn), ...listed]);
  const connect = createMutation(() => (connectAdminIntegrationMutation(queryClient)));
  const disconnect = createMutation(() => (disconnectAdminIntegrationMutation(queryClient)));
  // Check accounts (#275): the organization's accounts are probed through its hub and the
  // ones carrying the spoke role connect themselves. The last answer per organization is
  // kept so the accounts still waiting for the role show under it.
  const check = createMutation(() => (checkOrgAccountsMutation(queryClient)));
  let checked = $state<Record<string, OrgAccountsCheck>>({});
  // The accounts an organization has not connected are one line with a count, opened on request:
  // a large organization would otherwise fill the table with rows nobody can act on here (2026-11-02).
  let showWaiting = $state<Record<string, boolean>>({});
  let checking = $state<string | null>(null);
  // Check models (kobo#390): a Self-hosted row's connect probe again, one short answer
  // asked of each named model; the row's verdict per model and the gateway follow.
  const checkModels = createMutation(() => (checkSelfHostedModelsMutation(queryClient)));
  let checkingModels = $state<string | null>(null);

  // Slack and GitHub are rows like the rest (kobo#377): added through the catalog,
  // replaced by an Add with new values, removed like any connection. The room's own
  // needs read their credential from the row. An older install whose deployment config
  // still carries one shows it as a row marked so, with Replace and no Remove.
  let search = $state("");
  const all = $derived(integrations.data?.integrations ?? []);
  const matches = $derived((i: AdminIntegration) => i.name.toLowerCase().includes(search.trim().toLowerCase()));
  // Top-level rows: organizations, flat roles and service connections. Accounts sit under their organization.
  // A row with no parent is a root, whatever its kind: a Google Cloud project connected on
  // its own is written as kind "account" with no parent and must show (it did not, 2026-11-02).
  const roots = $derived(all.filter((i) => !i.spec.parent));
  const childrenOf = $derived((org: AdminIntegration) => all.filter((i) => i.spec.parent === org.id));
  const visibleRoots = $derived(roots.filter((r) => matches(r) || childrenOf(r).some(matches)));
  const connected = $derived(new Set(all.map((i) => i.vendor)));
  // Amplitude is one connection per data region (kobo#610): the regions the room does not hold yet.
  const amplitudeRegion = (i: AdminIntegration): string => i.spec.identity?.region || AMPLITUDE_REGIONS[0];
  const amplitudeOpen = $derived(
    AMPLITUDE_REGIONS.filter((r) => !all.some((i) => i.spec.auth === AMPLITUDE_AUTH && amplitudeRegion(i) === r)),
  );
  // A second AWS organization, a second Google Cloud project, a second Azure subscription, a second self-hosted
  // endpoint or a second MCP server is a second row, so those stay addable; Amplitude
  // stays until the room holds both of its data regions.
  // A listed vendor is one connection, so its tile goes once the room holds it.
  const addable = $derived(
    catalog
      .filter((c) => c.preset ? !all.some((i) => i.id === c.preset?.id)
        : c.id === "aws" || c.id === "gcp" || c.id === "azure" || c.id === SELF_HOSTED || c.id === MCP_SERVER || (c.auth === AMPLITUDE_AUTH ? amplitudeOpen.length > 0 : !connected.has(c.id)))
      .slice()
      .sort((a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: "base" })),
  );
  // The Add an integration list, narrowed by what the admin types.
  let tileSearch = $state("");
  const shownTiles = $derived(addable.filter((c) => {
    const q = tileSearch.trim().toLowerCase();
    return !q || c.name.toLowerCase().includes(q) || c.summary.toLowerCase().includes(q);
  }));

  let catalogOpen = $state(false);
  let form = $state<{
    entry: CatalogEntry;
    mode: "role" | "org" | "gcp" | "azure" | "other" | "replace";
    parent: AdminIntegration | null;
    vendor: string;
    name: string;
    address: string;
    base_access: "read" | "write";
    trust: "trusted" | "untrusted";
    values: Record<string, string>;
  } | null>(null);
  let formError = $state<string | null>(null);
  let removing = $state<AdminIntegration | null>(null);
  // The Google Cloud sheet's own choices (kobo#390, kobo#405): an organization (the
  // default) or a project, and whether a Vertex AI project's models serve the room.
  let gcpMode = $state<"project" | "parent">("parent");
  // The Azure sheet's own choice: a management group (the default) or one subscription.
  let azureMode = $state<"parent" | "subscription">("parent");
  // Atlassian: a service account's key (the default) or a user's email and token.
  let atlassianKind = $state<AtlassianKind>("service");
  let useVertex = $state(false);
  // Models only (2026-11-09): a project that serves the room's Vertex AI models and nothing else.
  let modelsOnly = $state(false);
  // The picker (2026-11-09): opened by Check projects on a Google Cloud folder or organization
  // row and by Check subscriptions on an Azure management group row, and right after one
  // connects, since nothing under it connects by itself.
  let pickerFor = $state<AdminIntegration | null>(null);
  const VERTEX_DEFAULT_LOCATION = "global";
  // The AWS sheet's own choices (kobo#390): an organization (its hub role) or one account
  // (a role the room assumes directly), and whether that account's Bedrock models serve
  // the room. Bedrock is per account, so the box is not offered on an organization.
  let awsMode = $state<"org" | "role" | "account" | "models">("org");
  let useBedrock = $state(false);
  const BEDROCK_DEFAULT_REGION = "us-east-1";
  // An MCP server connects only when it keeps its own audit log: the box the admin ticks.
  let keepsLog = $state(false);
  // How an MCP server signs the room in (kobo#616): the app behind it issues each agent a
  // token, trusting the room's identity or a client id and secret, or one fixed token.
  let mcpSignIn = $state<McpSignInKind>("identity");
  const mcpKind = $derived(MCP_SIGN_INS.find((k) => k.id === mcpSignIn) ?? MCP_SIGN_INS[0]);
  // The room groups an MCP server is offered to; none chosen offers it to every group.
  let mcpGroups = $state<string[]>([]);
  const issuesTokens = (i: AdminIntegration): boolean => i.spec.sign_in === "identity" || i.spec.sign_in === "client_secret";
  // The room never holds one of the app's tokens, so such a row has no tools to count.
  const toolsLine = (i: AdminIntegration): string => {
    if (issuesTokens(i)) return i.spec.sign_in === "identity" ? "Issues each agent its own token, trusting this room's identity" : "Issues each agent its own token, for a client id and secret";
    const read = i.spec.tools?.read.length ?? 0;
    const write = i.spec.tools?.write.length ?? 0;
    return `${read} read ${read === 1 ? "tool" : "tools"}, ${write} that can change things`;
  };

  // Datadog through the permission service (kobo#327): the gateway gets Datadog's
  // hosted MCP server as a target, so the address field stays and follows the Site
  // field until the person types their own.
  const DATADOG_AUTH = "datadog_service_account";
  const GITHUB_AUTH = "github_app";
  const SLACK_AUTH = "slack_config_token";
  // Okta: the gateway serves it from tools of its own, so the sheet has no MCP address.
  const OKTA_AUTH = "okta_token";
  // Google Workspace: nothing to type, and no MCP address either.
  const GWORKSPACE_AUTH = "google_workspace";
  // Kinds served from tools and not from a vendor's MCP server: the sheet asks for no address.
  const NO_ADDRESS_AUTHS = new Set<string>([OKTA_AUTH, GWORKSPACE_AUTH, FASTLY_AUTH]);
  // Kinds whose one API token the room checks with the vendor before it saves, by the vendor's name.
  const TOKEN_CHECKED: Record<string, string> = { [OKTA_AUTH]: "Okta", [FASTLY_AUTH]: "Fastly" };
  // Connections through the permission service: the keys go to it alone, the
  // vendor's MCP server becomes a gateway target, and the read/write choice does
  // not apply (the ceiling is the read permissions agents are granted).
  const SERVICE_AUTHS = new Set([DATADOG_AUTH, GITHUB_AUTH]);
  const VENDOR_OF_AUTH: Record<string, string> = { [DATADOG_AUTH]: "Datadog", [GITHUB_AUTH]: "GitHub" };
  // The room's own two (kobo#377): the values are held by the room itself, no read/write choice.
  const ROOM_AUTHS = new Set([GITHUB_AUTH, SLACK_AUTH]);
  function datadogMcpAddress(site: string): string {
    return `https://mcp.${site.trim() || "datadoghq.com"}/v1/mcp`;
  }
  let suggestedAddress = $state("");
  $effect(() => {
    if (!form || form.entry.auth !== DATADOG_AUTH) return;
    const next = datadogMcpAddress(form.values.site ?? "");
    untrack(() => {
      if (form && (form.address === "" || form.address === suggestedAddress)) form.address = next;
      suggestedAddress = next;
    });
  });

  // A deep link `#/admin/integrations/<vendor>` opens that vendor's form.
  $effect(() => {
    if (item && !form) {
      const preset = catalog.find((c) => tileId(c) === item);
      if (preset) openConnect(preset);
    }
  });

  function slug(name: string): string {
    return name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
  }

  function openConnect(preset: CatalogEntry | null, replacing: AdminIntegration | null = null): void {
    catalogOpen = false;
    formError = null;
    const entry = preset ?? OTHER;
    gcpMode = "parent";
    azureMode = "parent";
    useVertex = false;
    modelsOnly = false;
    // Replacing Atlassian opens on the kind the row was saved with: a row that names an email is a user account's.
    atlassianKind = entry.id === "atlassian" && replacing && (replacing.spec.auth === "basic_token" || replacing.spec.identity?.email) ? "user" : "service";
    awsMode = "org";
    useBedrock = false;
    const server = entry.id === MCP_SERVER;
    // A server that was connected as keeping its own audit log still does: the tick is the row's.
    keepsLog = Boolean(server && replacing?.spec.identity?.audit_log);
    // Replace opens on the way the server signs the room in today; a row from before the choice is a fixed token.
    mcpSignIn = entry.preset ? "token" : server && replacing ? (MCP_SIGN_INS.find((k) => k.id === replacing.spec.sign_in)?.id ?? "token") : "identity";
    mcpGroups = server && replacing ? [...(replacing.spec.groups ?? [])] : [];
    // Replacing keeps what is not secret: the row's own readable values fill the form (an
    // Atlassian account's email, a client id, a server's owner and token address), so only a
    // secret is typed again. A row saved by an earlier kind holds none of them and opens empty.
    const kept: Record<string, string | undefined> = replacing
      ? {
          ...Object.fromEntries(entry.fields.filter((f) => !f.secret).map((f) => [f.key, replacing.spec.identity?.[f.key]])),
          ...(server ? { token_url: replacing.spec.token_url } : {}),
        }
      : {};
    // Amplitude's second connection is the other data region, named for it; a connection
    // that is replaced stays in its own.
    const second = !replacing && entry.auth === AMPLITUDE_AUTH && amplitudeOpen.length < AMPLITUDE_REGIONS.length;
    const region = entry.auth !== AMPLITUDE_AUTH ? "" : replacing ? amplitudeRegion(replacing) : (amplitudeOpen[0] ?? AMPLITUDE_REGIONS[0]);
    form = {
      entry,
      mode: replacing ? "replace" : entry.id === "aws" ? "org" : entry.id === "gcp" ? "gcp" : entry.id === "azure" ? "azure" : "other",
      parent: null,
      vendor: entry.id,
      name: entry.preset?.name || replacing?.name || (entry.id === "aws" || entry.id === "gcp" || entry.id === "azure" || entry.id === SELF_HOSTED || server ? "" : second ? `${entry.name} ${region.toUpperCase()}` : entry.name),
      // A server's address is shown whole and sent back exactly as it stands.
      address: entry.preset?.url || (server && replacing?.spec.url) || (entry.address ?? ""),
      base_access: replacing ? replacing.base_access : "read",
      trust: "untrusted",
      // The AWS sheet binds the pasted ARN to `role_arn` whatever the catalogue field is called;
      // the Google Cloud sheet owns its fields the same way.
      values: entry.id === "aws" ? { role_arn: "", models_region: BEDROCK_DEFAULT_REGION }
        : entry.id === "gcp" ? { project: "", parent_resource: "", models_project: "", models_location: VERTEX_DEFAULT_LOCATION, change_service_account: "" }
        : entry.id === "azure" ? { tenant_id: "", client_id: "", parent_resource: "", subscription: "" }
        : Object.fromEntries(entry.fields.map((f) => [f.key, (f.key === "region" && region) || kept[f.key] || ""])),
    };
  }

  // Atlassian's service-account shape has no email: the key is the whole credential.
  function visibleFields(entry: CatalogEntry): CatalogField[] {
    if (entry.preset) return entry.fields;
    if (entry.id === MCP_SERVER) return entry.fields.filter((f) => (mcpKind.fields as readonly string[]).includes(f.key));
    if (entry.id !== "atlassian" || atlassianKind !== "service") return entry.fields;
    return entry.fields.filter((f) => f.key !== "email");
  }
  // A data region the room already holds a connection for is not offered again; a connection
  // that is replaced offers only its own.
  function fieldChoices(entry: CatalogEntry, f: CatalogField): { value: string; label: string }[] {
    if (entry.auth !== AMPLITUDE_AUTH) return f.choices ?? [];
    if (form?.mode === "replace") return (f.choices ?? []).filter((c) => c.value === form?.values.region);
    return (f.choices ?? []).filter((c) => (amplitudeOpen as readonly string[]).includes(c.value));
  }
  function fieldLabel(entry: CatalogEntry, f: CatalogField): string {
    if (entry.id === "atlassian" && f.key === "TOKEN") return ATLASSIAN_KINDS.find((k) => k.id === atlassianKind)?.tokenLabel ?? f.label;
    return f.label;
  }

  // The noun under a cloud's parent row: AWS accounts, Google Cloud projects, Azure subscriptions.
  const childNoun = (i: AdminIntegration): string => (i.vendor === "gcp" ? "project" : i.vendor === "azure" ? "subscription" : "account");
  // A parent whose units are picked from a list: a Google Cloud folder or organization, an Azure management group.
  const picked = (i: AdminIntegration): boolean => i.vendor === "gcp" || i.vendor === "azure";

  function handleCheck(org: AdminIntegration): void {
    if (picked(org)) {
      pickerFor = org;
      return;
    }
    checking = org.id;
    const noun = childNoun(org);
    check.mutate(org.id, {
      onSuccess: (out) => {
        checked = { ...checked, [org.id]: out };
        const n = out.connected.length;
        toast.success(
          n === 0 ? `No new ${noun}s` : `${n} ${noun}${n === 1 ? "" : "s"} connected`,
          out.without_role.length
            ? (org.vendor === "gcp"
              ? `${out.without_role.length} the identity cannot read yet. Grant it the roles there and check again.`
              : `${out.without_role.length} still without the role. Deploy the template to them and check again.`)
            : (org.vendor === "gcp" ? "The identity can read every project under it." : "Every account the hub can see carries the role."),
        );
      },
      onError: (err: unknown) => toast.error(`Could not check the ${noun}s`, errorMessage(err, "Try again.")),
      onSettled: () => (checking = null),
    });
  }

  function handleCheckModels(row: AdminIntegration): void {
    checkingModels = row.id;
    checkModels.mutate(row.id, {
      onSuccess: (out) => {
        const failed = out.models.filter((m) => !m.ok);
        toast[out.answering ? "success" : "error"](
          `${out.answering} of ${out.total} model${out.total === 1 ? "" : "s"} answer`,
          failed.length ? failed.map((m) => `${m.name} failed: ${m.reason ?? "no answer"}`).join("; ") : "Every model you named answered.",
        );
      },
      onError: (err: unknown) => toast.error("Could not check the models", errorMessage(err, "Try again.")),
      onSettled: () => (checkingModels = null),
    });
  }

  function submitConnect(event: SubmitEvent): void {
    event.preventDefault();
    if (!form) return;
    formError = null;
    const replacing = form.mode === "replace";
    const identity: Record<string, string> = {};
    const secrets: Record<string, string> = {};
    let auth: string = form.entry.auth;
    if (form.mode === "org" && (awsMode === "role" || awsMode === "models")) {
      auth = "aws_role";
      identity.role_arn = (form.values.role_arn ?? "").trim();
      if (useBedrock || awsMode === "models") {
        identity.models_provider = "bedrock";
        identity.models_region = (form.values.models_region ?? "").trim() || BEDROCK_DEFAULT_REGION;
      }
      // A models-only role: the room connects it with nothing to grant, so no agent is offered it.
      if (awsMode === "models") identity.models_only = "1";
    } else if (form.mode === "org") {
      auth = "aws_hub";
      identity.hub_role_arn = (form.values.role_arn ?? "").trim();
    } else if (form.mode === "gcp") {
      // Either scope may name the Vertex AI project (kobo#405); on a project it is the
      // project itself unless another was named.
      if (gcpMode === "parent") {
        auth = "gcp_parent";
        identity.parent_resource = (form.values.parent_resource ?? "").trim();
      } else {
        auth = "gcp_identity";
        identity.project = (form.values.project ?? "").trim();
        // The account approved changes run as, when the admin named one. Never on a
        // project that serves models only: it takes no changes.
        const changes = (form.values.change_service_account ?? "").trim();
        if (gcpChanges && changes && !(useVertex && modelsOnly)) identity.change_service_account = changes;
      }
      if (useVertex) {
        identity.models_provider = "vertex_ai";
        identity.models_project = (form.values.models_project ?? "").trim() || identity.project || "";
        identity.models_location = (form.values.models_location ?? "").trim() || VERTEX_DEFAULT_LOCATION;
        // A models-only project: held with nothing to grant, so no agent is offered it.
        if (gcpMode === "project" && modelsOnly) identity.models_only = "1";
      }
    } else if (form.mode === "azure") {
      // No secret: the app registration's two IDs, and the management group or the subscription.
      identity.tenant_id = (form.values.tenant_id ?? "").trim();
      identity.client_id = (form.values.client_id ?? "").trim();
      if (azureMode === "parent") {
        auth = "azure_parent";
        identity.parent_resource = (form.values.parent_resource ?? "").trim();
      } else {
        auth = "azure_subscription";
        identity.subscription = (form.values.subscription ?? "").trim();
      }
    } else {
      if (form.entry.id === "atlassian") auth = ATLASSIAN_KINDS.find((k) => k.id === atlassianKind)?.auth ?? auth;
      for (const f of visibleFields(form.entry)) {
        const v = (form.values[f.key] ?? "").trim();
        if (!v) continue;
        (f.secret ? secrets : identity)[f.key] = v;
      }
      // A listed vendor: the room fills in its name, its address, its owner and that it keeps a log.
      if (form.entry.preset) identity.catalog = form.entry.preset.id;
      if (auth === MCP_SERVER_AUTH && keepsLog) identity.audit_log = "yes";
      if (auth === MCP_SERVER_AUTH && mcpSignIn !== "token") identity.sign_in = mcpSignIn;
    }
    connect.mutate(
      {
        vendor: form.vendor || slug(form.name),
        name: form.name,
        address: form.address,
        base_access: form.base_access,
        trust: form.trust,
        auth: auth as never,
        identity,
        secrets,
        ...(auth === MCP_SERVER_AUTH ? { groups: [...mcpGroups] } : {}),
      },
      {
        onSuccess: (row) => {
          // Connected, and something about what it can reach needs a person: say that first.
          const warned = row.spec?.warnings ?? [];
          if (warned.length) toast.error(`${row.name} connected, with a warning`, warned.join(" "));
          else toast.success(replacing ? `${row.name} replaced` : `${row.name} connected`, row.state_detail ?? undefined);
          const openPicker = (form?.mode === "gcp" && gcpMode === "parent") || (form?.mode === "azure" && azureMode === "parent");
          form = null;
          // A folder, an organization or a management group connects nothing by itself: the picker opens on it.
          if (openPicker) pickerFor = row;
        },
        onError: (err: unknown) => {
          formError = errorMessage(err, "Could not connect. Try again.");
        },
      },
    );
  }

  /** The form a row opens again: the listed vendor's tile it was made from, else its vendor's own. */
  function formOf(row: AdminIntegration): CatalogEntry | undefined {
    return (row.spec.catalog && known.find((c) => c.preset?.id === row.spec.catalog)) || known.find((c) => !c.preset && c.id === row.vendor) || undefined;
  }
  /** Replace (kobo#377): the same Add, with new values, over the row the room holds
   * or the one the deployment config stands behind; the room's value wins. */
  function openReplace(row: AdminIntegration): void {
    const entry = formOf(row);
    if (entry) openConnect(entry, row);
  }

  function handleDisconnect(row: AdminIntegration): void {
    removing = null;
    disconnect.mutate(row.id, {
      onSuccess: () => toast.success(`${row.name} disconnected`),
      onError: (err: unknown) => toast.error("Could not disconnect", errorMessage(err, "Try again.")),
    });
  }

  const STATE: Record<string, { tone: "on" | "warn" | "fail"; label: string }> = {
    applied: { tone: "on", label: "Connected" },
    pending: { tone: "warn", label: "Pending" },
    failed: { tone: "fail", label: "Failed" },
  };

  const when = whenDay;
  function kindLabel(i: AdminIntegration): string {
    if (i.spec.kind === "org") {
      if (i.vendor === "azure") return "management group";
      if (i.vendor !== "gcp") return "organization";
      return i.spec.parent_resource?.startsWith("organizations/") ? "organization" : "folder";
    }
    if (i.spec.kind === "account" || i.spec.parent) return childNoun(i);
    if (i.vendor === SELF_HOSTED) return "models";
    return i.vendor === "aws" || i.vendor === "gcp" ? childNoun(i) : "connection";
  }
  const PROVIDER_NAMES: Record<string, string> = { vertex_ai: "Vertex AI", bedrock: "Bedrock" };
  // "Models: Vertex AI, <project>, <location>" for a Google Cloud row (the Vertex AI project
  // an organization names, or a project row's own), "Models: Bedrock, <region>" for AWS.
  const modelsLabel = (i: AdminIntegration): string | null => {
    const m = i.spec.models;
    if (!m || Array.isArray(m)) return null;
    const where = m.provider === "vertex_ai" ? [m.project ?? i.spec.project, m.location] : [m.location ?? m.region];
    return `${i.spec.models_only ? "Models only" : "Models"}: ${PROVIDER_NAMES[m.provider] ?? m.provider}, ${where.filter(Boolean).join(", ")}`;
  };
  // A project connected under an organization that names it as the Vertex AI project
  // says the same line as its parent (kobo#405); the spec stays on the parent alone.
  const servesModelsLine = (i: AdminIntegration): string | null => {
    const own = modelsLabel(i);
    if (own) return own;
    const parent = i.spec.parent ? all.find((p) => p.id === i.spec.parent) : undefined;
    const pm = parent?.spec.models;
    return pm && !Array.isArray(pm) && pm.provider === "vertex_ai" && pm.project && pm.project === i.spec.project ? modelsLabel(parent!) : null;
  };
  // A Self-hosted row (kobo#390): the host alone (never the key, never the path), how many
  // of its models answer, and the ones that did not, each with the server's sentence.
  const selfHosted = (i: AdminIntegration): boolean => i.spec.auth === SELF_HOSTED_AUTH;
  const ownModels = (i: AdminIntegration): SelfHostedModel[] => (Array.isArray(i.spec.models) ? i.spec.models : []);
  function hostOf(url: string | undefined): string {
    try {
      return url ? new URL(url).host : "";
    } catch {
      return url ?? "";
    }
  }
  function modelsCount(i: AdminIntegration): string {
    const models = ownModels(i);
    const ok = models.filter((m) => m.ok).length;
    const noun = `model${models.length === 1 ? "" : "s"}`;
    return ok === models.length ? `${models.length} ${noun}` : `${ok} of ${models.length} ${noun} answer`;
  }
  const formTitle = $derived(
    !form ? "" : form.mode === "org" ? (awsMode === "org" ? "Connect an AWS organization" : "Connect an AWS account") : form.mode === "gcp" ? "Connect Google Cloud" : form.mode === "azure" ? "Connect Azure" : form.mode === "replace" ? `Replace ${form.name}` : form.entry.id === SELF_HOSTED ? "Connect self-hosted models" : form.entry.preset ? `Connect ${form.entry.preset.name}` : form.entry.id === MCP_SERVER ? "Connect an MCP server" : `Add ${form.name || "an integration"}`,
  );
  const fromDeployment = (i: AdminIntegration): boolean => i.spec.source === "deployment";
  const roomOwn = (i: AdminIntegration): boolean => ROOM_VENDORS.has(i.vendor) && i.spec.source !== "access";
  // Every connection whose form takes something typed offers the save again from its row: a
  // new token, a new client secret, a server's new address. Nothing reads a stored credential
  // back, a connected vendor's tile leaves the Add an integration list, and removing the
  // connection to type it again would revoke every grant on it. Not a cloud, whose row is
  // changed by Edit, by its picker and by Check; not a self-hosted endpoint, which stays
  // addable; not a connection with nothing to type (Google Workspace); and not one whose
  // vendor has no form here.
  const CLOUDS = new Set(["aws", "gcp", "azure"]);
  function replaceable(i: AdminIntegration): boolean {
    if (ROOM_VENDORS.has(i.vendor)) return roomOwn(i);
    if (CLOUDS.has(i.vendor) || selfHosted(i)) return false;
    const entry = formOf(i);
    return entry !== undefined && (entry.id === MCP_SERVER || entry.fields.some((f) => f.secret));
  }
</script>

<section class="panel page" aria-labelledby="integrations-heading">
  <div>
    <h2 id="integrations-heading" class="page__title">Integrations</h2>
    <p class="page__lead">
      The vendors agents can reach. A cloud is an organization or management group with the accounts,
      projects or subscriptions connected under it, or one project or subscription; a service vendor is one connection. Slack
      and GitHub connect the same way, and the room's own needs ride the same credential. What each
      agent may do there is granted under Permissions.
    </p>
  </div>

  <div class="page__toolbar">
    <input class="field__input page__search" type="search" placeholder="Search integrations" bind:value={search} aria-label="Search integrations" />
    <button type="button" class="btn btn--primary" onclick={() => { tileSearch = ""; catalogOpen = true; }}>Add integration</button>
  </div>

  {#if integrations.isPending}
    <p class="page__foot">Reading what the room is connected to…</p>
  {:else if integrations.isError}
    <p class="page__foot">Could not read the integrations just now.</p>
  {:else}
    <div class="table-card">
      <table class="panel__table">
        <thead>
          <tr><th>Name</th><th>Kind</th><th>Status</th><th>Added</th><th class="panel__cell--right"></th></tr>
        </thead>
        <tbody>
          {#if all.length === 0 && !search.trim()}
            <tr><td colspan="5"><p class="panel__empty">Nothing connected yet. Add an integration: Slack so the room can make agents' Slack apps, GitHub for the room's own pull requests, an AWS organization, a Google Cloud project, an Azure subscription, or a vendor the room holds one connection to.</p></td></tr>
          {/if}
          {#each visibleRoots as i (i.id)}
            <tr>
              <td>
                <div class="who">
                  <VendorMark id={i.spec.catalog ?? i.vendor} name={i.name} size={16} />
                  <div class="who__text">
                    <span class="name">{i.name}</span>
                    {#if i.spec.url}<span class="quiet addr">{i.spec.url}</span>{/if}
                    {#if i.spec.auth === OKTA_AUTH && i.spec.identity?.domain}<span class="quiet addr">{i.spec.identity.domain}</span>{/if}
                    {#if i.spec.auth === AMPLITUDE_AUTH}<span class="addr">Data region: {amplitudeRegion(i).toUpperCase()}</span>{/if}
                    {#if i.spec.auth === WIZ_AUTH && i.spec.identity?.data_center}<span class="addr">Data center: {i.spec.identity.data_center}</span>{/if}
                    <!-- Connected, and reaching nothing: what the permission service's check warned of. -->
                    {#each i.spec.warnings ?? [] as warning (warning)}<span class="addr fail">{warning}</span>{/each}
                    {#if i.spec.auth === MCP_SERVER_AUTH}
                      <span class="addr">{toolsLine(i)}</span>
                      {#if i.spec.identity?.owner}<span class="quiet addr">Owner: {i.spec.identity.owner}</span>{/if}
                      {#if i.spec.groups?.length}<span class="addr">Only for agents in {i.spec.groups.join(", ")}</span>{/if}
                    {/if}
                    {#if i.spec.project}<span class="quiet addr">{i.spec.project}</span>{/if}
                    {#if i.spec.change_service_account}<span class="addr">Changes run as {i.spec.change_service_account}</span>{/if}
                    {#if i.write_access}<span class="addr">{writeLine(i.write_access.by)}</span>{/if}
                    {#if i.spec.parent_resource}<span class="quiet addr">{i.spec.parent_resource}</span>{/if}
                    {#if i.spec.subscription}<span class="quiet addr">{i.spec.subscription}</span>{/if}
                    {#if servesModelsLine(i)}<span class="addr">{servesModelsLine(i)}</span>{/if}
                    {#if selfHosted(i)}
                      <span class="addr">{SELF_HOSTED_SUMMARY}</span>
                      <span class="quiet addr">{hostOf(i.spec.base_url)}</span>
                      <span class="addr">{modelsCount(i)}</span>
                      {#each ownModels(i).filter((m) => !m.ok) as m (m.name)}
                        <span class="addr fail">{m.name} failed{m.reason ? `: ${m.reason}` : ""}</span>
                      {/each}
                    {/if}
                    {#if i.vendor === "slack"}<span class="quiet addr">Lets the room create agents' Slack apps.</span>{/if}
                    {#if i.vendor === "github" && i.spec.source !== "access"}<span class="quiet addr">The room's own pull requests and agent repositories{i.spec.room_only ? "" : "; what each agent may reach is picked on its Access tab"}.</span>{/if}
                    {#if i.spec.source === "access" && i.spec.kind !== "org"}<span class="quiet addr">in the permission service{i.spec.ceiling?.length ? `, ${i.spec.ceiling.length} permission${i.spec.ceiling.length === 1 ? "" : "s"} agents may ask for` : ""}</span>{/if}
                  </div>
                </div>
              </td>
              <td><span class="chip">{kindLabel(i)}</span></td>
              <td>
                {#if disconnect.isPending && disconnect.variables === i.id}
                  <span class="status status--warn" title="Removing from the permission service, the secrets and the gateway; the gateway's pull request takes a moment.">
                    <span class="status__dot" aria-hidden="true"></span>Removing…
                  </span>
                {:else}
                  <span class="status status--{STATE[i.state]?.tone ?? "warn"}" title={i.state_detail ?? ""}>
                    <span class="status__dot" aria-hidden="true"></span>{STATE[i.state]?.label ?? i.state}
                  </span>
                {/if}
              </td>
              <td class="quiet">{when(i.created_at)}</td>
              <td class="panel__cell--right">
                {#if i.spec.kind === "org"}
                  <button type="button" class="btn btn--quiet" disabled={checking !== null} onclick={() => handleCheck(i)}>
                    {checking === i.id ? "Checking…" : `Check ${childNoun(i)}s`}
                  </button>
                {/if}
                {#if selfHosted(i)}
                  <button type="button" class="btn btn--quiet" disabled={checkingModels !== null} onclick={() => handleCheckModels(i)}>
                    {checkingModels === i.id ? "Checking…" : "Check models"}
                  </button>
                {/if}
                {#if i.spec.pull_request}
                  <a class="btn btn--quiet" href={i.spec.pull_request} target="_blank" rel="noreferrer">Pull request</a>
                {/if}
                {#if fromDeployment(i)}
                  <!-- The deployment config carries it (an older install). A value pasted here
                       is held by the room and wins, the way a fresh install does it. -->
                  <span class="quiet" title="Set in the deployment config. Replace to hold it in the room instead; the room's value wins.">set in the deployment config</span>
                  <button type="button" class="btn btn--quiet" onclick={() => openReplace(i)}>Replace</button>
                {:else}
                  {#if replaceable(i)}
                    <button type="button" class="btn btn--quiet" onclick={() => openReplace(i)}>Replace</button>
                  {/if}
                  {#if hasEdit(i)}
                    <button type="button" class="btn btn--quiet" aria-label={`Edit ${i.name}`} onclick={() => openEdit(i)}>Edit</button>
                  {/if}
                  <button type="button" class="btn btn--quiet" disabled={disconnect.isPending} onclick={() => (removing = i)}>Remove</button>
                {/if}
              </td>
            </tr>
            {#each childrenOf(i).filter((c) => !search.trim() || matches(c) || matches(i)) as c (c.id)}
              <tr class="child">
                <td>
                  <div class="who">
                    <span class="child__tick" aria-hidden="true">└</span>
                    <VendorMark id={c.vendor || i.vendor} name={c.name} size={14} />
                    <div class="who__text">
                      <span class="name">{c.name}</span>
                      {#if c.spec.account_id}<span class="quiet addr">{c.spec.account_id}</span>{/if}
                      {#if c.spec.project}<span class="quiet addr">{c.spec.project}</span>{/if}
                      {#if c.spec.subscription}<span class="quiet addr">{c.spec.subscription}</span>{/if}
                      {#if modelsLabel(c)}<span class="addr">{modelsLabel(c)}</span>{/if}
                      {#if c.spec.change_service_account}<span class="addr">Changes run as {c.spec.change_service_account}</span>{/if}
                      {#if c.write_access}<span class="addr">{writeLine(c.write_access.by)}</span>{/if}
                      {#if c.spec.ceiling?.length}<span class="quiet addr">{c.spec.ceiling.length} permission{c.spec.ceiling.length === 1 ? "" : "s"} agents may ask for</span>{/if}
                    </div>
                  </div>
                </td>
                <td><span class="chip">{childNoun(c)}</span></td>
                <td>
                  <span class="status status--{STATE[c.state]?.tone ?? "warn"}" title={c.state_detail ?? ""}>
                    <span class="status__dot" aria-hidden="true"></span>{STATE[c.state]?.label ?? c.state}
                  </span>
                </td>
                <td class="quiet">{when(c.created_at)}</td>
                <td class="panel__cell--right">
                  {#if hasEdit(c)}
                    <button type="button" class="btn btn--quiet" aria-label={`Edit ${c.name}`} onclick={() => openEdit(c)}>Edit</button>
                  {/if}
                  <button type="button" class="btn btn--quiet" disabled={disconnect.isPending} onclick={() => (removing = c)}>Remove</button>
                </td>
              </tr>
            {/each}
            {#if (checked[i.id]?.without_role ?? []).length}
              {@const waiting = checked[i.id]?.without_role ?? []}
              <tr class="child child--summary">
                <td colspan="4">
                  <div class="who">
                    <span class="child__tick" aria-hidden="true">└</span>
                    <span class="summary">
                      {waiting.length} {i.vendor === "gcp" ? (waiting.length === 1 ? "project is" : "projects are") : (waiting.length === 1 ? "account is" : "accounts are")} not connected yet.
                      {i.vendor === "gcp" ? "Grant the identity the roles on the ones you want, then check again." : "Deploy the template to the ones you want, then check again."}
                    </span>
                  </div>
                </td>
                <td class="panel__cell--right">
                  <button type="button" class="btn btn--quiet" aria-expanded={showWaiting[i.id] ? "true" : "false"} onclick={() => (showWaiting[i.id] = !showWaiting[i.id])}>{showWaiting[i.id] ? "Hide" : "Show"}</button>
                </td>
              </tr>
              {#if showWaiting[i.id]}
              {#each checked[i.id]?.without_role ?? [] as w (w.id)}
              <tr class="child child--waiting">
                <td>
                  <div class="who">
                    <span class="child__tick" aria-hidden="true">└</span>
                    <VendorMark id={i.vendor} name={w.name} size={14} />
                    <div class="who__text">
                      <span class="name">{w.name}</span>
                      <span class="quiet addr">{w.id}</span>
                    </div>
                  </div>
                </td>
                <td><span class="chip">{childNoun(i)}</span></td>
                <td>
                  <span class="status status--warn" title={w.reason ?? ""}>
                    <span class="status__dot" aria-hidden="true"></span>{i.vendor === "gcp" ? "Not granted yet" : "No role yet"}
                  </span>
                </td>
                <td class="quiet"></td>
                <td class="panel__cell--right quiet">{i.vendor === "gcp" ? "Grant the identity the roles, then check again" : "Deploy the template, then check again"}</td>
              </tr>
              {/each}
              {/if}
            {/if}
          {:else}
            {#if search.trim()}
              <tr><td colspan="5"><p class="panel__empty">No integration matches that.</p></td></tr>
            {/if}
          {/each}
        </tbody>
      </table>
    </div>
  {/if}
</section>

<Modal open={catalogOpen} title="Add an integration" size="wide" onclose={() => (catalogOpen = false)}>
  <p class="catalog__lead">Pick a vendor. The room holds one connection to it and lends agents only what you grant under Permissions. Self-hosted models is the one that is only models: name an endpoint you run and its models join the pickers.</p>
  <input class="catalog__search" type="search" bind:value={tileSearch} placeholder="Search" aria-label="Search the vendors" autocomplete="off" />
  <div class="catalog">
    {#each shownTiles as c (tileId(c))}
      <div class="catalog__card">
        <VendorMark id={tileId(c)} name={c.name} size={22} />
        <div class="catalog__text">
          <span class="catalog__name">{c.name}</span>
          <p class="catalog__desc">{c.summary}</p>
        </div>
        <button type="button" class="btn catalog__add" aria-label={`Add ${c.name}`} onclick={() => openConnect(c)}>Add</button>
      </div>
    {:else}
      <p class="panel__empty">No vendor by that name. Any MCP server connects by its address: search for "MCP server".</p>
    {/each}
  </div>
</Modal>

<Modal open={form !== null} title={formTitle} size={form?.vendor === "aws" || form?.vendor === "gcp" || form?.mode === "azure" ? "wide" : "default"} onclose={() => (form = null)}>
  {#if form && form.mode === "org"}
    <form id="integration-form" class="form" onsubmit={submitConnect}>
      <label class="field">
        <span>{awsMode === "org" ? "Name for this organization" : "Name for this account"}</span>
        <input id="integration-name" type="text" bind:value={form.name} placeholder={awsMode === "org" ? "e.g. acme-aws" : "e.g. acme-models"} required autocomplete="off" />
      </label>
      <AwsConnect
        bind:roleArn={form.values.role_arn}
        bind:mode={awsMode}
        bind:useBedrock
        bind:bedrockRegion={form.values.models_region}
        pickShape
        integration={slug(form.name) || "aws"}
      />
      {#if formError}<p class="page__foot fail">{formError}</p>{/if}
    </form>
  {:else if form && form.mode === "gcp"}
    <form id="integration-form" class="form" onsubmit={submitConnect}>
      <label class="field">
        <span>Name for this connection</span>
        <input id="integration-name" type="text" bind:value={form.name} placeholder={gcpMode === "parent" ? "e.g. example-org" : "e.g. example-prod"} required autocomplete="off" />
      </label>
      <ConnectGoogleCloudSheet
        bind:mode={gcpMode}
        bind:project={form.values.project}
        bind:parentResource={form.values.parent_resource}
        bind:useVertex
        bind:modelsOnly
        bind:vertexProject={form.values.models_project}
        bind:location={form.values.models_location}
        bind:changeAccount={form.values.change_service_account}
        takesChanges={gcpChanges}
        integration={slug(form.name) || "gcp"}
      />
      {#if formError}<p class="page__foot fail">{formError}</p>{/if}
      {#if connect.isPending}
        <p class="page__foot busy" role="status"><span class="spin" aria-hidden="true"></span>
          {gcpMode === "parent" ? (useVertex ? "Checking the Vertex AI project, saving the organization, then listing its projects to pick from." : "Saving the organization, then listing its projects to pick from.") : "Checking the project with Google Cloud."}
        </p>
      {/if}
    </form>
  {:else if form && form.mode === "azure"}
    <form id="integration-form" class="form" onsubmit={submitConnect}>
      <label class="field">
        <span>Name for this connection</span>
        <input id="integration-name" type="text" bind:value={form.name} placeholder={azureMode === "parent" ? "e.g. example-azure" : "e.g. example-prod"} required autocomplete="off" />
      </label>
      <ConnectAzureSheet
        bind:mode={azureMode}
        bind:tenantId={form.values.tenant_id}
        bind:clientId={form.values.client_id}
        bind:managementGroup={form.values.parent_resource}
        bind:subscription={form.values.subscription}
      />
      {#if formError}<p class="page__foot fail">{formError}</p>{/if}
      {#if connect.isPending}
        <p class="page__foot busy" role="status"><span class="spin" aria-hidden="true"></span>
          {azureMode === "parent" ? "Signing in to Azure, saving the management group, then listing its subscriptions to pick from." : "Signing in to Azure and reading the subscription."}
        </p>
      {/if}
    </form>
  {:else if form}
    <form id="integration-form" class="form" onsubmit={submitConnect}>
      {#if !form.entry.preset}
        <label class="field">
          <span>{form.entry.id === SELF_HOSTED ? "Name for this endpoint" : form.entry.id === MCP_SERVER ? "Name for this server" : "Name"}</span>
          <input id="integration-name" type="text" bind:value={form.name} placeholder={form.entry.id === SELF_HOSTED ? "e.g. lab-gpu-pool" : form.entry.id === MCP_SERVER ? "e.g. Order tools" : ""} required autocomplete="off" readonly={form.entry.id === MCP_SERVER && form.mode === "replace"} />
        </label>
      {/if}
      {#if form.entry.id === "atlassian"}
        <fieldset class="field">
          <legend>Credential</legend>
          {#each ATLASSIAN_KINDS as k (k.id)}
            <label><input type="radio" name="atlassian_kind" value={k.id} bind:group={atlassianKind} /> {k.label}</label>
          {/each}
        </fieldset>
      {/if}
      {#if form.entry.id === MCP_SERVER && !form.entry.preset}
        <McpSignIn bind:signIn={mcpSignIn} tokenUrl={form.values.token_url ?? ""} address={form.address} />
      {/if}
      {#each visibleFields(form.entry) as f (f.key)}
        <label class="field">
          <span>{fieldLabel(form.entry, f)}{#if f.optional} <span class="quiet">(optional)</span>{/if}</span>
          {#if f.choices}
            <select id="integration-{f.key}" bind:value={form.values[f.key]} required>
              {#each fieldChoices(form.entry, f) as c (c.value)}
                <option value={c.value}>{c.label}</option>
              {/each}
            </select>
          {:else if f.multiline}
            <textarea id="integration-{f.key}" rows="6" bind:value={form.values[f.key]} placeholder={f.placeholder ?? ""} autocomplete="off" spellcheck="false" required={!f.optional}></textarea>
          {:else}
            <input
              id="integration-{f.key}"
              type={f.secret ? "password" : "text"}
              bind:value={form.values[f.key]}
              autocomplete="off"
              placeholder={f.placeholder ?? ""}
              required={!f.optional}
            />
          {/if}
        </label>
      {/each}
      {#if form.entry.preset}
        <p class="page__foot">
          {form.entry.preset.token_help}
          {#if form.entry.preset.token_url}<a href={form.entry.preset.token_url} target="_blank" rel="noopener noreferrer">Open that page</a>.{/if}
          Every agent granted {form.entry.preset.name} calls it with this one key, so use a key that belongs to a service account or a shared account, not to one person.
        </p>
      {:else if form.entry.note}<p class="page__foot">{form.entry.note}{#if form.entry.id === MCP_SERVER} {mcpKind.note}{/if}</p>{/if}
      {#if form.entry.auth === SLACK_AUTH}
        <!-- Nothing for the gateway and no read/write choice: the pair is the room's own. -->
      {:else if form.entry.auth === SELF_HOSTED_AUTH}
        <!-- Only models: nothing is leased, so no address for the gateway and no read/write choice. -->
      {:else if form.entry.auth === AMPLITUDE_AUTH}
        <!-- Amplitude's own server for the data region, read-only: no address and no read/write choice. -->
      {:else if form.entry.auth === WIZ_AUTH}
        <!-- Wiz's own server, read only: no address and no read/write choice. -->
      {:else if form.entry.auth === MCP_SERVER_AUTH}
        {#if !form.entry.preset}
          <label class="field">
            <span>Server address</span>
            <input id="integration-address" type="url" bind:value={form.address} placeholder="https://tools.example.com/mcp" pattern="https://.+" required />
          </label>
          <p class="page__foot">HTTPS only. Give the whole address, path included. The room calls the server at exactly this address and adds nothing to it.</p>
        {/if}
        <fieldset class="field">
          <legend>Agents may</legend>
          {#if mcpSignIn === "token"}
            <label><input type="radio" name="base_access" value="read" bind:group={form.base_access} /> use the tools it marks read-only</label>
            <label><input type="radio" name="base_access" value="write" bind:group={form.base_access} /> use every tool</label>
          {:else}
            <label><input type="radio" name="base_access" value="read" bind:group={form.base_access} /> be issued a token for reading</label>
            <label><input type="radio" name="base_access" value="write" bind:group={form.base_access} /> be issued a token for reading, or for reading and writing</label>
          {/if}
        </fieldset>
        {#if mcpSignIn !== "token"}
          <p class="page__foot">The app holds each token to what it was issued for. The room asks for reading, or for reading and writing, as the agent is granted; it cannot tell this server's tools apart itself.</p>
        {/if}
        {#if form.entry.preset}
          <p class="page__foot">The room calls {form.entry.preset.name}'s own server at <span class="catalog__address">{form.entry.preset.url}</span>.</p>
        {:else}
          <label class="check">
            <input id="integration-audit_log" type="checkbox" bind:checked={keepsLog} required />
            <span>This server keeps its own audit log of the calls it takes</span>
          </label>
        {/if}
        <McpGroups bind:groups={mcpGroups} />
      {:else if form.entry.auth === DATADOG_AUTH}
        <label class="field">
          <span>Datadog MCP server</span>
          <input id="integration-address" type="url" bind:value={form.address} placeholder="https://mcp.datadoghq.com/v1/mcp" />
        </label>
        <p class="page__foot">Agents reach it with their own leased key; change this only if your site differs.</p>
      {:else if form.entry.auth === GITHUB_AUTH}
        <label class="field">
          <span>GitHub MCP server <span class="quiet">(optional)</span></span>
          <input id="integration-address" type="url" bind:value={form.address} placeholder="https://api.githubcopilot.com/mcp" />
        </label>
        <p class="page__foot">Agents reach it with their own leased token, read-only; leave this blank for GitHub.com.</p>
      {:else}
        {#if !NO_ADDRESS_AUTHS.has(form.entry.auth)}
          <label class="field">
            <span>Vendor's MCP address <span class="quiet">(optional)</span></span>
            <input id="integration-address" type="url" bind:value={form.address} placeholder="https://" />
          </label>
          <p class="page__foot">The whole address, path included. The room calls it exactly as given.</p>
        {/if}
        {#if writeByRequest.includes(form.entry.id)}
          <!-- Write access at this vendor is asked for one change at a time, through an
               assistant, so there is no "read and write" to choose here. -->
          <p class="page__foot">
            Agents read here once their owner turns read access on. Write access is requested one change at a time, through an assistant, and reviewed.
          </p>
        {:else}
          <!-- The choice lifts what agents may be granted here to the vendor's write
               permissions too; an agent still asks for each and a reviewer decides. -->
          <fieldset class="field">
            <legend>Agents may</legend>
            <label><input type="radio" name="base_access" value="read" bind:group={form.base_access} /> read</label>
            <label><input type="radio" name="base_access" value="write" bind:group={form.base_access} /> read and write</label>
          </fieldset>
        {/if}
      {/if}
      {#if formError}<p class="page__foot fail">{formError}</p>{/if}
      {#if connect.isPending}
        <p class="page__foot busy" role="status"><span class="spin" aria-hidden="true"></span>
          {#if form.entry.auth === SLACK_AUTH}Checking the room can keep the pair, then saving it.
          {:else if form.entry.auth === SELF_HOSTED_AUTH}Listing the models at the address, then asking each one you named for a short answer.
          {:else if form.entry.auth === GITHUB_AUTH && !accessOn}Saving the app for the room.
          {:else if SERVICE_AUTHS.has(form.entry.auth)}Checking with {VENDOR_OF_AUTH[form.entry.auth]}, then adding its MCP server to the gateway. This can take up to a minute.
          {:else if TOKEN_CHECKED[form.entry.auth]}Checking the token with {TOKEN_CHECKED[form.entry.auth]}, then saving it.
          {:else if form.entry.auth === GWORKSPACE_AUTH}Checking that agents have Google addresses here.
          {:else if form.entry.auth === MCP_SERVER_AUTH && mcpSignIn !== "token"}Asking the app for a token, then adding the server to the gateway. This can take up to a minute.
          {:else if form.entry.auth === MCP_SERVER_AUTH}Asking the server for its tools, then adding it to the gateway. This can take up to a minute.
          {:else if form.entry.auth === AMPLITUDE_AUTH}Checking the service account with Amplitude, then adding its MCP server to the gateway. This can take up to a minute.
          {:else if form.entry.auth === WIZ_AUTH}Checking the client ID and secret with Wiz, then adding its MCP server to the gateway. This can take up to a minute.
          {:else if form.vendor === "aws"}Checking the role with AWS.
          {:else}Storing the credential and adding the target to the gateway. This can take a moment.{/if}
        </p>
      {/if}
      {#if form.entry.auth === SELF_HOSTED_AUTH}
        <p class="page__foot">The key, if you give one, is kept by the room itself and never shown again. The row connects as long as one model answers; the ones that do not are marked on it, and Check models asks again.</p>
      {:else if ROOM_AUTHS.has(form.entry.auth)}
        <p class="page__foot">The values are kept by the room itself and never shown again{#if form.entry.auth === GITHUB_AUTH && accessOn}; the permission service checks the app with GitHub before anything is saved{/if}.</p>
      {:else if form.entry.auth === MCP_SERVER_AUTH && mcpSignIn === "identity"}
        <p class="page__foot">No secret is kept anywhere: the app trusts this room's identity. Each agent asks for this connection on its Access tab.</p>
      {:else if form.entry.auth === MCP_SERVER_AUTH || form.entry.auth === AMPLITUDE_AUTH || form.entry.auth === WIZ_AUTH}
        <p class="page__foot">The {form.entry.preset ? "key" : form.entry.auth === MCP_SERVER_AUTH && mcpSignIn === "token" ? "token" : "client secret"} is kept by the permission service alone and never shown again. Each agent asks for this connection on its Access tab.</p>
      {:else if SERVICE_AUTHS.has(form.entry.auth)}
        <p class="page__foot">The keys are kept for the permission service alone and never shown again; it checks them with {VENDOR_OF_AUTH[form.entry.auth]} before anything is saved.</p>
      {:else if form.entry.fields.some((f) => f.secret)}
        <p class="page__foot">Secret values are stored in the room's secrets service and never shown again.</p>
      {/if}
    </form>
  {/if}
  {#snippet footer()}
    <button type="button" class="btn" onclick={() => (form = null)}>Cancel</button>
    <button type="submit" form="integration-form" class="btn btn--primary" disabled={connect.isPending}>
      {#if connect.isPending}<span class="spin spin--btn" aria-hidden="true"></span>{form?.vendor === "aws" ? "Checking with AWS…" : form?.vendor === "gcp" ? "Checking with Google Cloud…" : form?.mode === "azure" ? "Checking with Azure…" : form?.vendor === SELF_HOSTED ? "Checking the models…" : form?.entry.preset ? `Checking with ${form.entry.preset.name}…` : form?.vendor === MCP_SERVER ? "Checking the server…" : form?.entry.auth === AMPLITUDE_AUTH ? "Checking with Amplitude…" : form?.entry.auth === WIZ_AUTH ? "Checking with Wiz…" : form && SERVICE_AUTHS.has(form.entry.auth) && (form.entry.auth !== GITHUB_AUTH || accessOn) ? `Checking with ${VENDOR_OF_AUTH[form.entry.auth]}…` : "Saving…"}
      {:else}{form?.vendor === "aws" || form?.vendor === "gcp" || form?.mode === "azure" || form?.vendor === SELF_HOSTED || (form?.vendor === MCP_SERVER && form.mode !== "replace") ? "Connect" : form?.mode === "replace" ? "Replace" : "Add"}{/if}
    </button>
  {/snippet}
</Modal>

<Modal open={editing !== null} title={editing ? `Edit ${editing.name}` : ""} onclose={() => (editing = null)}>
  <form id="change-account-form" class="form" onsubmit={submitEdit}>
    {#if editing && takesChangeAccount(editing)}
      <label class="field">
        <span>Service account for changes (optional)</span>
        <input id="change-account" type="email" bind:value={editAccount} autocomplete="off" spellcheck="false" placeholder="changes@my-project-1234.iam.gserviceaccount.com" pattern={"[A-Za-z0-9._+\\-]+@[A-Za-z0-9.\\-]+\\.gserviceaccount\\.com"} />
      </label>
      <p class="edit__note">Approved changes run as this account. Reads never use it.</p>
    {/if}
    {#if editing?.write_access}
      {@const setting = editing.write_access}
      <fieldset class="ways">
        <legend class="ways__title">Write access is asked for</legend>
        {#each WRITE_WAYS as way (way.value)}
          <label class="ways__one" class:ways__one--on={editWrite === way.value}>
            <input type="radio" name="write-access" value={way.value} bind:group={editWrite} disabled={saving} aria-describedby="write-access-{way.value}" />
            <span class="ways__text">
              <span class="ways__label">{way.label}{#if setting.default === way.value}<span class="chip ways__default">Default</span>{/if}</span>
              <span class="ways__help" id="write-access-{way.value}">{way.help}</span>
            </span>
          </label>
        {/each}
        <p class="edit__note">
          {#if editing.spec.kind === "org"}Every {childNoun(editing)} under it follows this unless it says otherwise.{" "}{/if}A reviewer approves every request either way. What agents already hold stays.
        </p>
      </fieldset>
    {/if}
    {#if editError}<p class="page__foot fail">{editError}</p>{/if}
  </form>
  {#snippet footer()}
    <button type="button" class="btn" onclick={() => (editing = null)}>Cancel</button>
    <button type="submit" form="change-account-form" class="btn btn--primary" disabled={saving}>
      {#if saving}<span class="spin spin--btn" aria-hidden="true"></span>Saving…{:else}Save{/if}
    </button>
  {/snippet}
</Modal>

{#if pickerFor}
  <OrgUnitPicker integrationId={pickerFor.id} name={pickerFor.name} vendor={pickerFor.vendor} onclose={() => (pickerFor = null)} />
{/if}

<Modal open={removing !== null} title={removing ? `Remove ${removing.name}?` : ""} size="narrow" onclose={() => (removing = null)}>
  <p class="page__lead">
    {#if removing?.spec.kind === "org" && removing.vendor === "gcp"}
      The organization is removed from the permission service. Its projects must be removed first.{#if modelsLabel(removing)} Its Vertex AI models come off the New agent and Change model lists and off the model gateway; agents already on one of them keep their setting until their model is changed.{/if}
    {:else if removing?.spec.kind === "org" && removing.vendor === "azure"}
      The management group is removed from the permission service. Its subscriptions must be removed first.
    {:else if removing?.spec.kind === "org"}
      The organization is removed from the permission service. Its accounts must be removed first.
    {:else if removing && selfHosted(removing)}
      Its models come off the New agent and Change model lists and off the model gateway; agents already on one of them keep their setting until their model is changed. The key, if there was one, is forgotten.
    {:else if removing && modelsLabel(removing)}
      The connection is removed from the permission service and every grant on it is revoked. Its models come off the New agent and Change model lists and off the model gateway; agents already on one of them keep their setting until their model is changed.
    {:else if removing?.vendor === "slack"}
      The room forgets its Slack config tokens. Agents keep the Slack apps they already have, but no new app can be connected until Slack is added again, or the deployment config carries a pair; every agent's Slack row greys out until then.
    {:else if removing?.vendor === "github" && removing.spec.source !== "access"}
      The room forgets the GitHub app. Its own pull requests (skills, tooling) stop until GitHub is added again, or the deployment config carries an app{#if !removing.spec.room_only}; the connection is removed from the permission service and every grant on it is revoked, and GitHub's tools come off the gateway{/if}.
    {:else}
      The connection is removed from the permission service and every grant on it is revoked; any credential is deleted from the secrets service and the vendor removed from the gateway.
    {/if}
  </p>
  {#snippet footer()}
    <button type="button" class="btn" onclick={() => (removing = null)}>Cancel</button>
    <button type="button" class="btn btn--danger" onclick={() => removing && handleDisconnect(removing)}>Remove</button>
  {/snippet}
</Modal>

<style>
  .busy { display: flex; align-items: center; gap: 0.5rem; }
  .spin { display: inline-block; width: 0.9em; height: 0.9em; border-radius: 50%; border: 2px solid currentColor; border-right-color: transparent; animation: spin 0.8s linear infinite; flex: none; }
  .spin--btn { margin-right: 0.4rem; vertical-align: -0.1em; }
  @keyframes spin { to { transform: rotate(360deg); } }

  .child td:first-child { padding-left: 1.25rem; }
  .check { display: flex; align-items: center; gap: var(--space-sm); color: var(--ink); cursor: pointer; }
  .check input { margin: 0; }
  /* The mark beside the name, the name and its line under it to the right. */
  .who { display: flex; align-items: center; gap: var(--space-sm); min-width: 0; }
  .who__text { display: flex; flex-direction: column; min-width: 0; }
  .child--waiting .name { color: var(--muted); font-weight: 500; }
  .child--summary .summary { color: var(--ink); }
  .child__tick { margin-right: 0.35rem; color: var(--muted); }
  .name { font-weight: 600; }
  .quiet { color: var(--muted); font-size: 0.85rem; }
  .fail { color: var(--fail); }
  .addr { display: block; font-size: 0.75rem; }
  /* What the field is for, in ink. */
  .edit__note { margin: 0; color: var(--ink); font-size: 0.9rem; line-height: 1.45; }
  .ways { display: flex; min-width: 0; flex-direction: column; gap: var(--space-xs); margin: 0; padding: 0; border: 0; }
  .ways__title { padding: 0 0 var(--space-2xs); color: var(--ink); font-size: 0.9rem; font-weight: 600; }
  .ways__one { display: grid; grid-template-columns: auto minmax(0, 1fr); align-items: start; column-gap: var(--space-sm); padding: var(--space-sm) var(--space-md); border: 1px solid var(--border); border-radius: var(--radius-sm); background: var(--panel); cursor: pointer; }
  .ways__one--on { border-color: var(--accent); background: var(--accent-soft); }
  .ways__one input { margin: 0.2rem 0 0; accent-color: var(--accent); }
  .ways__text { display: flex; min-width: 0; flex-direction: column; gap: 0.15rem; }
  .ways__label { display: flex; flex-wrap: wrap; align-items: center; gap: var(--space-xs); color: var(--ink); font-size: 0.9rem; font-weight: 600; }
  .ways__default { font-weight: 500; }
  .ways__help { color: var(--ink); font-size: 0.85rem; line-height: 1.45; }
  .pick {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-md);
    padding: 12px var(--space-md);
    border-bottom: 1px solid var(--border);
  }
  .pick:last-child { border-bottom: none; }
  .pick__desc { margin: 2px 0 0; }

  /* The vendor catalog: a two-column grid of cards. */
  .catalog__lead {
    margin: 0 0 var(--space-md);
    color: var(--ink);
    font-size: 0.875rem;
  }

  .catalog__address {
    font-family: var(--font-display-mono);
    font-size: 0.92em;
    overflow-wrap: anywhere;
  }

  .catalog__search {
    width: 100%;
    max-width: 22rem;
    margin-bottom: var(--space-sm);
  }

  .catalog {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(17rem, 1fr));
    gap: var(--space-sm);
  }

  .catalog__card {
    display: grid;
    grid-template-columns: auto minmax(0, 1fr) auto;
    align-items: center;
    gap: var(--space-sm);
    padding: var(--space-md);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--panel);
    transition: border-color 0.15s ease, background 0.15s ease;
  }

  .catalog__card:hover {
    border-color: var(--ring);
    background: color-mix(in oklab, var(--accent-soft) 50%, var(--panel));
  }


  .catalog__text {
    min-width: 0;
  }

  .catalog__name {
    color: var(--ink);
    font-size: 0.92rem;
    font-weight: 600;
  }

  .catalog__desc {
    margin: 0.15rem 0 0;
    color: var(--ink);
    font-size: 0.8rem;
    line-height: 1.45;
  }

  .catalog__add {
    align-self: center;
  }
</style>
