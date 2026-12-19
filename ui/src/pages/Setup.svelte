<script lang="ts">
  // The room's setup form: the one thing a new room needs before anyone can
  // make an agent is a model, so this asks where it is. Three steps on one
  // card, each shown once the one before it is answered: the place, the key
  // (when the place takes one), the model. Finishing connects the place and
  // offers the models, the same two changes the admin panel's Integrations
  // and Models pages make; a room set up here is edited there afterwards.
  //
  // The Agents page shows this in place of an empty list while the room has
  // no model (`setupQuery`), and it is also its own page, `#/setup`, so an
  // admin can open it again to add another place.
  import { createQuery, useQueryClient } from "@tanstack/svelte-query";
  import ErrorState from "../components/ErrorState.svelte";
  import Skeleton from "../components/Skeleton.svelte";
  import { errorMessage, findSetupModels, finishSetup, type SetupPlace } from "../lib/api";
  import { setupQuery } from "../lib/queries";
  import { formatHash, navigate } from "../lib/router.svelte";
  import { toast } from "../lib/toast.svelte";

  const queryClient = useQueryClient();
  const setup = createQuery(() => setupQuery());

  let placeId = $state("");
  let address = $state("");
  let key = $state("");
  // What the place answered: `null` until it is asked.
  let found = $state<string[] | null>(null);
  let chosen = $state<string[]>([]);
  let typed = $state("");
  let finding = $state(false);
  let finishing = $state(false);
  let problem = $state("");

  const places = $derived(setup.data?.places ?? []);
  const place = $derived<SetupPlace | undefined>(places.find((p) => p.id === placeId));
  // A hosted place has one address, so the form does not ask for it.
  const asksAddress = $derived(place !== undefined && place.key !== "needed");
  const canFind = $derived(
    place !== undefined && address.trim() !== "" && (place.key !== "needed" || key.trim() !== "") && !finding,
  );
  const picked = $derived(found !== null && found.length === 0 ? (typed.trim() ? [typed.trim()] : []) : chosen);

  function choose(next: SetupPlace): void {
    placeId = next.id;
    address = next.address;
    key = "";
    found = null;
    chosen = [];
    typed = "";
    problem = "";
  }

  // Changing the address or the key un-answers the step after it.
  function changed(): void {
    found = null;
    chosen = [];
    problem = "";
  }

  async function find(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    if (!canFind) return;
    finding = true;
    problem = "";
    try {
      const out = await findSetupModels({ address: address.trim(), key: key.trim() });
      found = out.models;
      chosen = out.models.length === 1 ? [out.models[0]] : [];
    } catch (err) {
      problem = errorMessage(err, "The room could not ask that address. Try again.");
    } finally {
      finding = false;
    }
  }

  function toggle(name: string): void {
    chosen = chosen.includes(name) ? chosen.filter((n) => n !== name) : [...chosen, name];
  }

  async function finish(): Promise<void> {
    if (place === undefined || picked.length === 0 || finishing) return;
    finishing = true;
    problem = "";
    try {
      const out = await finishSetup({ place: place.id, address: address.trim(), key: key.trim(), models: picked });
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["setup"] }),
        queryClient.invalidateQueries({ queryKey: ["catalog", "models"] }),
        queryClient.invalidateQueries({ queryKey: ["admin"] }),
      ]);
      const left = out.failed.length > 0 ? ` ${out.failed.map((f) => f.name).join(", ")} did not answer and was left out.` : "";
      toast.success("Your room is ready", `${out.offered.join(", ")} can now run agents.${left}`);
      navigate({ page: "dashboard" });
    } catch (err) {
      problem = errorMessage(err, "The room could not finish. Try again.");
    } finally {
      finishing = false;
    }
  }
</script>

<div class="setup">
  {#if setup.isPending}
    <Skeleton rows={4} />
  {:else if setup.isError}
    <ErrorState message={errorMessage(setup.error, "Couldn't load the setup form.")} onretry={() => setup.refetch()} />
  {:else if !setup.data.admin}
    <h1 class="setup__title">This room is not set up yet</h1>
    <p class="setup__lead">A room admin needs to open it and choose a model. Then you can make an agent.</p>
  {:else}
    <h1 class="setup__title">{setup.data.needed ? "Set up your room" : "Add a model"}</h1>
    <p class="setup__lead">
      {#if setup.data.needed}
        Agents need a model to think with. Tell the room where yours is and you can make your first agent.
      {:else}
        Your room already has a model. Add another place here{#if setup.data.admin_panel}, or manage them all under
          <a href={formatHash({ page: "admin", pane: "models" })}>Admin, Models</a>{/if}.
      {/if}
    </p>

    <fieldset class="field field--group setup__step">
      <legend class="setup__step-title"><span class="setup__number">1</span> Where is your model?</legend>
      <div class="setup__places">
        {#each places as p (p.id)}
          <label class="setup__place" class:setup__place--on={placeId === p.id}>
            <input type="radio" name="place" value={p.id} checked={placeId === p.id} onchange={() => choose(p)} />
            <span>{p.label}</span>
          </label>
        {/each}
      </div>
    </fieldset>

    {#if place}
      <form class="setup__step" onsubmit={find}>
        <p class="setup__step-title"><span class="setup__number">2</span> {place.key === "needed" ? "Your API key" : "Its address"}</p>
        {#if asksAddress}
          <label class="field">
            <span class="field__label">Address</span>
            <input class="field__input" type="url" bind:value={address} oninput={changed}
              placeholder="http://10.0.0.5:8000" autocomplete="off" spellcheck="false" />
            <span class="field__help">
              {#if place.address}
                Filled in for {place.label}. Change it if yours listens somewhere else.
              {:else}
                Any server that answers the way OpenAI's does, such as vLLM, llama.cpp or a company gateway.
              {/if}
            </span>
          </label>
        {/if}
        {#if place.key !== "none"}
          <label class="field">
            <span class="field__label">API key{place.key === "optional" ? " (if it takes one)" : ""}</span>
            <input class="field__input" type="password" bind:value={key} oninput={changed} autocomplete="off" />
            <span class="field__help">Kept in the room's secret store. It is never shown again.</span>
          </label>
        {/if}
        <div>
          <button type="submit" class="btn" class:btn--primary={found === null} disabled={!canFind}>
            {finding ? "Asking…" : found === null ? "Find models" : "Find again"}
          </button>
        </div>
      </form>
    {/if}

    {#if place && found !== null}
      <div class="setup__step">
        <p class="setup__step-title"><span class="setup__number">3</span> Which model?</p>
        {#if found.length === 0}
          <label class="field">
            <span class="field__label">Model name</span>
            <input class="field__input" type="text" bind:value={typed} autocomplete="off" spellcheck="false" />
            <span class="field__help">It answered but gave no list. Type the model's name as that place calls it.</span>
          </label>
        {:else}
          <div class="setup__models">
            {#each found as name (name)}
              <label class="field__choice">
                <input type="checkbox" checked={chosen.includes(name)} onchange={() => toggle(name)} />
                <span class="setup__model">{name}</span>
              </label>
            {/each}
          </div>
          <p class="field__help">Pick one or a few. Each is asked a short question before it is offered.</p>
        {/if}
        <div>
          <button type="button" class="btn btn--primary" disabled={picked.length === 0 || finishing} onclick={finish}>
            {finishing ? "Checking the model…" : "Finish"}
          </button>
        </div>
      </div>
    {/if}

    {#if problem}
      <p class="setup__problem" role="alert">{problem}</p>
    {/if}
  {/if}
</div>

<style>
  .setup {
    display: flex;
    flex-direction: column;
    gap: var(--space-md);
    max-width: 38rem;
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

  .setup__step {
    display: flex;
    flex-direction: column;
    gap: var(--space-sm);
    padding-top: var(--space-md);
    border-top: 1px solid var(--border);
  }

  .setup__step-title {
    display: flex;
    align-items: center;
    gap: var(--space-xs);
    margin: 0;
    padding: 0;
    color: var(--ink);
    font-size: 1rem;
    font-weight: 600;
  }

  .setup__number {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 1.5rem;
    height: 1.5rem;
    border-radius: 50%;
    background: var(--ink);
    color: var(--panel);
    font-size: 0.8rem;
  }

  .setup__places {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(15rem, 1fr));
    gap: var(--space-xs);
    margin-top: var(--space-sm);
  }

  .setup__place {
    display: flex;
    align-items: center;
    gap: var(--space-xs);
    padding: var(--space-sm);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    color: var(--ink);
    font-size: 0.9rem;
    cursor: pointer;
  }

  .setup__place--on {
    border-color: var(--ink);
  }

  .setup__models {
    display: flex;
    flex-direction: column;
    gap: var(--space-xs);
    max-height: 16rem;
    overflow-y: auto;
  }

  .setup__model {
    font-family: var(--font-display-mono);
    font-size: 0.85rem;
  }

  .setup__problem {
    margin: 0;
    color: var(--fail);
    font-size: 0.9rem;
  }
</style>
