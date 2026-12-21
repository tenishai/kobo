<script module lang="ts">
  // What the first finish offered, kept outside any one instance of the form:
  // the Agents page shows the form only while the room has no model, so the
  // instance that finished is gone the moment it succeeds, and the page
  // `#/setup` picks the done state up from here.
  let ready = $state<string[] | null>(null);
</script>

<script lang="ts">
  // The room's setup form: the one thing a new room needs before anyone can
  // make an agent is a model, so this asks where it comes from. There are
  // two ways and the form shows two cards: a key from a company that runs
  // models, or a model the person runs themselves. Each asks one thing (the
  // key, or nothing at all when the room finds the model server itself),
  // then offers one model, already picked. Finishing connects the place and
  // offers the model, the same two changes the admin panel's Integrations
  // and Models pages make; a room set up here is edited there afterwards.
  //
  // The Agents page shows this in place of an empty list while the room has
  // no model (`setupQuery`), and it is also its own page, `#/setup`, so an
  // admin can open it again to add a model.
  //
  // The first finish ends on a done state, on `#/setup`: the room is ready,
  // one button goes on to the first agent, and under it is where the
  // person's own assistant connects (`ConnectAssistantCard`).
  import { createQuery, useQueryClient } from "@tanstack/svelte-query";
  import ConnectAssistantCard from "../components/ConnectAssistantCard.svelte";
  import ErrorState from "../components/ErrorState.svelte";
  import Skeleton from "../components/Skeleton.svelte";
  import { errorMessage, findSetupModels, finishSetup, lookForLocalModels, type SetupPlace } from "../lib/api";
  import { setupQuery } from "../lib/queries";
  import { formatHash, navigate } from "../lib/router.svelte";
  import { toast } from "../lib/toast.svelte";

  const queryClient = useQueryClient();
  const setup = createQuery(() => setupQuery());

  type Way = "key" | "own";
  // A place that answered: what to connect, and the models it serves.
  type Source = { place: string; label: string; address: string; key: string; models: string[]; suggested: string | null };

  let way = $state<Way | "">("");
  let key = $state("");
  // The company the person names when the key does not say.
  let namedId = $state("");
  let address = $state("");
  let addressKey = $state("");
  // Whether the address fields show: always where the room knows no model
  // server on its own computer, otherwise once the person asks for them.
  let elsewhere = $state(false);
  // `null` until the room has looked on its own computer.
  let nearby = $state<Source[] | null>(null);
  // What answered, and the model to offer: `source` is an index into `sources`.
  let sources = $state<Source[] | null>(null);
  let source = $state(0);
  let model = $state("");
  let busy = $state<"" | "looking" | "asking" | "finishing">("");
  let problem = $state("");

  const places = $derived(setup.data?.places ?? []);
  const held = $derived(setup.data?.held ?? []);
  const keyPlaces = $derived(places.filter((p) => p.kind === "key"));
  const hasNearby = $derived(places.some((p) => p.kind === "local"));
  const typedPlace = $derived(places.find((p) => p.kind === "address"));
  const companies = $derived(keyPlaces.map((p) => p.label).join(" or "));
  const nearbyNames = $derived(places.filter((p) => p.kind === "local").map((p) => p.label).join(" or "));

  // A company's keys begin its own way; the longest beginning that fits wins.
  const told = $derived.by<SetupPlace | undefined>(() => {
    const text = key.trim();
    const fits = keyPlaces.filter((p) => p.key_prefix && text.startsWith(p.key_prefix));
    return fits.sort((a, b) => b.key_prefix.length - a.key_prefix.length)[0];
  });
  const heldPlaces = $derived(keyPlaces.filter((p) => held.includes(p.id)));
  // The people who must say which company: a key that does not tell, or no
  // key typed while the room keeps more than one.
  const mustName = $derived(key.trim() !== "" ? told === undefined : heldPlaces.length > 1);
  const nameable = $derived(key.trim() !== "" ? keyPlaces : heldPlaces);
  const keyPlace = $derived.by<SetupPlace | undefined>(() => {
    if (key.trim() !== "") return told ?? keyPlaces.find((p) => p.id === namedId);
    return heldPlaces.length === 1 ? heldPlaces[0] : heldPlaces.find((p) => p.id === namedId);
  });
  const chosen = $derived(sources?.[source]);
  const several = $derived((sources ?? []).reduce((n, s) => n + s.models.length, 0) > 1);

  function article(name: string): string {
    return new RegExp("^[AEIOU]").test(name) ? "an" : "a";
  }

  function reset(): void {
    sources = null;
    source = 0;
    model = "";
    problem = "";
  }

  function answered(next: Source[]): void {
    sources = next;
    const first = next.findIndex((s) => s.models.length > 0);
    source = first < 0 ? 0 : first;
    model = next[source]?.suggested ?? next[source]?.models[0] ?? "";
  }

  function choose(next: Way): void {
    if (way === next) return;
    way = next;
    reset();
    if (next === "own" && hasNearby && nearby === null) void look();
    else if (next === "own" && nearby !== null && nearby.length > 0 && !elsewhere) answered(nearby);
  }

  async function look(): Promise<void> {
    busy = "looking";
    reset();
    try {
      const found = await lookForLocalModels();
      nearby = found.map((f) => ({ place: f.id, label: f.label, address: f.address, key: "", models: f.models, suggested: f.suggested }));
      if (nearby.length > 0 && !elsewhere) answered(nearby);
    } catch (err) {
      nearby = [];
      problem = errorMessage(err, "The room could not look just now. Try again.");
    } finally {
      busy = "";
    }
  }

  function showElsewhere(on: boolean): void {
    elsewhere = on;
    reset();
    if (!on && nearby !== null && nearby.length > 0) answered(nearby);
  }

  async function ask(event: SubmitEvent, place: SetupPlace | undefined, where: string, secret: string): Promise<void> {
    event.preventDefault();
    if (place === undefined || where.trim() === "" || busy !== "") return;
    busy = "asking";
    reset();
    try {
      const out = await findSetupModels({ place: place.id, address: where.trim(), key: secret.trim() });
      answered([{ place: place.id, label: place.kind === "address" ? out.host : place.label, address: where.trim(), key: secret.trim(), models: out.models, suggested: out.suggested }]);
    } catch (err) {
      problem = errorMessage(err, "The room could not ask that address. Try again.");
    } finally {
      busy = "";
    }
  }

  function pick(event: Event): void {
    const [index, ...rest] = (event.currentTarget as HTMLSelectElement).value.split(":");
    source = Number(index);
    model = rest.join(":");
  }

  async function finish(): Promise<void> {
    if (chosen === undefined || model.trim() === "" || busy !== "") return;
    const first = setup.data?.needed ?? true;
    busy = "finishing";
    problem = "";
    try {
      const out = await finishSetup({ place: chosen.place, address: chosen.address, key: chosen.key, models: [model.trim()] });
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["setup"] }),
        queryClient.invalidateQueries({ queryKey: ["catalog", "models"] }),
        queryClient.invalidateQueries({ queryKey: ["admin"] }),
      ]);
      if (first) {
        ready = out.offered;
        navigate({ page: "setup" });
        return;
      }
      toast.success("Model added", `${out.offered.join(", ")} can now run agents.`);
      if (!setup.data?.admin_panel) navigate({ page: "dashboard" });
      else navigate({ page: "admin", pane: "models" });
    } catch (err) {
      problem = errorMessage(err, "The room could not finish. Try again.");
    } finally {
      busy = "";
    }
  }

  function firstAgent(): void {
    ready = null;
    navigate({ page: "dashboard" });
  }
</script>

<div class="setup">
  {#if ready}
    <h1 class="setup__title">Your room is ready</h1>
    <p class="setup__lead">{ready.join(", ")} can now run agents.</p>
    <div>
      <button type="button" class="btn btn--primary" onclick={firstAgent}>Make your first agent</button>
    </div>
    <ConnectAssistantCard />
  {:else if setup.isPending}
    <Skeleton rows={4} />
  {:else if setup.isError}
    <ErrorState message={errorMessage(setup.error, "Couldn't load the setup form.")} onretry={() => setup.refetch()} />
  {:else if !setup.data.admin}
    <h1 class="setup__title">This room is not set up yet</h1>
    <p class="setup__lead">A room admin needs to open it and choose a model. Then you can make an agent.</p>
  {:else}
    <h1 class="setup__title">{setup.data.needed ? "Give your room a model" : "Add a model"}</h1>
    <p class="setup__lead">
      {#if setup.data.needed}
        Agents think with an AI model. The room does not come with one, so it uses yours. Choose where yours comes from.
      {:else}
        Your room already has a model. Add another here{#if setup.data.admin_panel}, or see them all under
          <a href={formatHash({ page: "admin", pane: "models" })}>Admin, Models</a>{/if}.
      {/if}
    </p>

    <div class="setup__ways" role="radiogroup" aria-label="Where your model comes from">
      <label class="setup__way" class:setup__way--on={way === "key"}>
        <input type="radio" name="way" value="key" checked={way === "key"} onchange={() => choose("key")} />
        <span class="setup__way-title">An API key</span>
        <span class="setup__way-text">From {companies}. Their models run your agents, and the use is billed to your account with them.</span>
      </label>
      <label class="setup__way" class:setup__way--on={way === "own"}>
        <input type="radio" name="way" value="own" checked={way === "own"} onchange={() => choose("own")} />
        <span class="setup__way-title">A model you run yourself</span>
        <span class="setup__way-text">
          {#if hasNearby}
            {nearbyNames} on the computer this room runs on, or a model server at another address. No account with a model company needed.
          {:else}
            A model server at an address you give. No account with a model company needed.
          {/if}
        </span>
      </label>
    </div>

    {#if way === "key"}
      <form class="setup__step" onsubmit={(e) => ask(e, keyPlace, keyPlace?.address ?? "", key)}>
        <label class="field">
          <span class="field__label">API key</span>
          <input class="field__input" type="password" bind:value={key} oninput={reset} autocomplete="off" spellcheck="false"
            placeholder={heldPlaces.length > 0 ? "Leave empty to use the key the room has" : ""} />
          <span class="field__help">
            Make one at
            {#each keyPlaces as p, i (p.id)}{#if i > 0}{" or "}{/if}<a href={p.key_url} target="_blank" rel="noopener noreferrer">{p.label}</a>{/each}.
            The room keeps it safe and never shows it again.
          </span>
        </label>
        {#if key.trim() !== "" && told}
          <p class="setup__note" role="status">That is {article(told.label)} {told.label} key.</p>
        {:else if key.trim() === "" && heldPlaces.length === 1}
          <p class="setup__note" role="status">The room already has your {heldPlaces[0].label} key.</p>
        {/if}
        {#if mustName}
          <fieldset class="field field--group">
            <legend class="field__label">{key.trim() !== "" ? "Which company gave you this key?" : "Which company's models?"}</legend>
            <div class="setup__names">
              {#each nameable as p (p.id)}
                <label class="field__choice">
                  <input type="radio" name="company" value={p.id} checked={namedId === p.id} onchange={() => { namedId = p.id; reset(); }} />
                  <span>{p.label}</span>
                </label>
              {/each}
            </div>
          </fieldset>
        {/if}
        {#if sources === null}
          <div>
            <button type="submit" class="btn btn--primary" disabled={keyPlace === undefined || busy !== ""}>
              {busy === "asking" ? "Checking the key…" : "Continue"}
            </button>
          </div>
        {/if}
      </form>
    {/if}

    {#if way === "own"}
      {#if hasNearby && !elsewhere}
        <div class="setup__step">
          {#if busy === "looking" || nearby === null}
            <p class="setup__note" role="status">Looking for {nearbyNames} on the room's computer…</p>
          {:else if nearby.length > 0}
            <p class="setup__note" role="status">Found {nearby.map((s) => s.label).join(" and ")} on the room's computer.</p>
          {:else}
            <p class="setup__note" role="status">
              Nothing answered on the room's computer. Start {nearbyNames} there, then look again.
            </p>
            <div><button type="button" class="btn btn--primary" onclick={look}>Look again</button></div>
          {/if}
        </div>
      {:else if typedPlace}
        <form class="setup__step" onsubmit={(e) => ask(e, typedPlace, address, addressKey)}>
          <label class="field">
            <span class="field__label">Address</span>
            <input class="field__input" type="url" bind:value={address} oninput={reset}
              placeholder="http://10.0.0.5:8000" autocomplete="off" spellcheck="false" />
            <span class="field__help">Any server that answers the way OpenAI's does, such as vLLM, llama.cpp or a company gateway.</span>
          </label>
          <label class="field">
            <span class="field__label">API key (only if it takes one)</span>
            <input class="field__input" type="password" bind:value={addressKey} oninput={reset} autocomplete="off" />
          </label>
          {#if sources === null}
            <div>
              <button type="submit" class="btn btn--primary" disabled={address.trim() === "" || busy !== ""}>
                {busy === "asking" ? "Asking…" : "Continue"}
              </button>
            </div>
          {/if}
        </form>
      {/if}
    {/if}

    {#if way !== "" && sources !== null && chosen}
      <div class="setup__step">
        {#if chosen.models.length === 0}
          <label class="field">
            <span class="field__label">Model name</span>
            <input class="field__input" type="text" bind:value={model} autocomplete="off" spellcheck="false" />
            <span class="field__help">{chosen.label} answered but gave no list. Type the model's name as it is called there.</span>
          </label>
        {:else if !several}
          <p class="setup__note">
            Your agents will use <span class="setup__model">{model}</span>, the model {chosen.label} serves.
            You can add more later{#if setup.data.admin_panel}{" "}under Admin, Models{/if}.
          </p>
        {:else}
          <label class="field">
            <span class="field__label">Model</span>
            <select class="setup__model" value={`${source}:${model}`} onchange={pick}>
              {#each sources as s, i (s.place)}
                {#if sources.length > 1}
                  <optgroup label={s.label}>
                    {#each s.models as name (name)}<option value={`${i}:${name}`}>{name}</option>{/each}
                  </optgroup>
                {:else}
                  {#each s.models as name (name)}<option value={`${i}:${name}`}>{name}</option>{/each}
                {/if}
              {/each}
            </select>
            <span class="field__help">
              The room picked one to start with. Change it if you like.
              You can add more later{#if setup.data.admin_panel}{" "}under Admin, Models{/if}.
            </span>
          </label>
        {/if}
        <div>
          <button type="button" class="btn btn--primary" disabled={model.trim() === "" || busy !== ""} onclick={finish}>
            {busy === "finishing" ? "Checking the model…" : setup.data.needed ? "Finish" : "Add model"}
          </button>
        </div>
      </div>
    {/if}

    {#if problem}
      <p class="setup__problem" role="alert">{problem}</p>
    {/if}

    {#if way === "own" && hasNearby && typedPlace && busy !== "looking"}
      <div>
        <button type="button" class="setup__other" onclick={() => showElsewhere(!elsewhere)}>
          {elsewhere ? "Look on the room's computer instead" : "My model is at another address"}
        </button>
      </div>
    {/if}
  {/if}
</div>

<style>
  .setup {
    display: flex;
    flex-direction: column;
    gap: var(--space-md);
    max-width: 40rem;
    margin: var(--space-lg) auto;
    padding: var(--space-xl);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    background: var(--panel);
  }

  .setup__title {
    margin: 0;
    color: var(--ink);
    font-size: 1.35rem;
    font-weight: 600;
    letter-spacing: -0.01em;
  }

  .setup__lead {
    margin: 0;
    color: var(--ink);
    font-size: 0.95rem;
  }

  .setup__ways {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(15rem, 1fr));
    gap: var(--space-sm);
  }

  .setup__way {
    position: relative;
    display: flex;
    flex-direction: column;
    gap: var(--space-xs);
    padding: var(--space-md);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    color: var(--ink);
    cursor: pointer;
  }

  .setup__way:hover {
    border-color: var(--muted);
  }

  .setup__way--on,
  .setup__way--on:hover {
    border-color: var(--ink);
    box-shadow: inset 0 0 0 1px var(--ink);
    background: var(--accent-soft);
  }

  /* The card is the control: its radio stays for the keyboard and for a
     screen reader, out of sight. */
  .setup__way input {
    position: absolute;
    opacity: 0;
    pointer-events: none;
  }

  .setup__way:focus-within {
    outline: 2px solid var(--ring);
    outline-offset: 2px;
  }

  .setup__way-title {
    font-size: 1rem;
    font-weight: 600;
  }

  .setup__way-text {
    font-size: 0.875rem;
    line-height: 1.45;
  }

  .setup__step {
    display: flex;
    flex-direction: column;
    gap: var(--space-sm);
    padding-top: var(--space-md);
    border-top: 1px solid var(--border);
  }

  .setup__note {
    margin: 0;
    color: var(--ink);
    font-size: 0.9rem;
  }

  .setup__names {
    display: flex;
    gap: var(--space-md);
  }

  .setup__model {
    font-family: var(--font-display-mono);
    font-size: 0.85rem;
  }

  select.setup__model {
    width: 100%;
  }

  /* The quiet way out of the step above: a link, so it reads as one. */
  .setup__other {
    padding: 0;
    border: none;
    background: none;
    color: var(--ink);
    font: inherit;
    font-size: 0.875rem;
    text-decoration: underline;
    text-underline-offset: 0.15em;
    cursor: pointer;
  }

  .setup__problem {
    margin: 0;
    color: var(--fail);
    font-size: 0.9rem;
  }
</style>
