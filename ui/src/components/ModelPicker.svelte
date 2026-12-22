<script lang="ts">
  // The model list, shared by New agent and the Harness's Change model, and
  // the helper model's list under each. One list across the clouds
  // (kobo#405): each row names the model as the room names it and carries a
  // small grey tag saying where it comes from (`provider_tag`: GCP, AWS,
  // Azure, Self-hosted) when the room's model gateway is on. A model whose
  // cloud is not connected, or that the gateway cannot reach, stays in the
  // list but cannot be picked, and its row says why; so does a helper the
  // agent cannot take. A list of radios rather than a select, because a
  // select cannot say why a row is off.
  //
  // A row is the model's name and nothing graded: the room once printed
  // "Best (most expensive)", "Balanced" and "Fast (cheapest)" here. The
  // grade an org list may still carry (`tier`) only keeps a family's models
  // together and in the order the list had.
  import type { CatalogModel } from "../lib/api";

  let {
    models,
    value,
    onchange,
    disabled = false,
    name,
    label = "Model",
    none = undefined,
    marked = undefined,
  }: {
    models: (CatalogModel & { withdrawn?: boolean })[];
    value: string;
    onchange: (id: string) => void;
    disabled?: boolean;
    /** The radio group's name; one picker per form. */
    name: string;
    label?: string;
    /** A last row that picks no model at all (its value is ""), named by
     * this text: the helper model's "no helper". */
    none?: string;
    /** The id of the model that is the room's default, which carries a
     * "Room default" chip: the helper model's lists. */
    marked?: string | null;
  } = $props();

  const ORDER = ["best", "balanced", "fast"];

  const tagged = $derived(models.some((m) => m.provider_tag));
  // When the org list grades any model, only its graded models are offered,
  // a family's together (2026-09-29). A model an admin ticked from a cloud's
  // own list, or a self-hosted one (kobo#390), has no grade; with the
  // gateway on it is offered too, after the graded ones. A model the agent
  // still holds is always shown.
  const graded = $derived(models.some((m) => m.family && m.tier));
  const offered = $derived.by((): (CatalogModel & { withdrawn?: boolean })[] => {
    const rows = graded ? models.filter((m) => (m.family && m.tier) || tagged || m.withdrawn) : models.slice();
    if (!graded) return rows;
    const rank = (m: CatalogModel): number => (m.family && m.tier ? 0 : 1);
    return rows.sort(
      (a, b) =>
        rank(a) - rank(b) ||
        (a.family ?? "").localeCompare(b.family ?? "") ||
        ORDER.indexOf(a.tier as string) - ORDER.indexOf(b.tier as string),
    );
  });
</script>

<div class="models" role="radiogroup" aria-label={label}>
  {#each offered as model (model.id)}
    {@const off = model.available === false}
    <label class="model-row" class:model-row--off={off} aria-disabled={off || undefined}>
      <input
        type="radio"
        {name}
        value={model.id}
        checked={value === model.id}
        disabled={disabled || off}
        onchange={() => onchange(model.id)}
      />
      <span class="model-row__text">
        <span class="model-row__name">{model.label}</span>
        {#if model.provider_tag}
          <span class="model-row__tag">{model.provider_tag}</span>
        {/if}
        {#if marked && model.id === marked}
          <span class="model-row__tag model-row__tag--pick">Room default</span>
        {/if}
        {#if model.withdrawn}
          <span class="model-row__reason">No longer offered as a helper</span>
        {:else if off && model.reason}
          <span class="model-row__reason">{model.reason}</span>
        {/if}
      </span>
    </label>
  {/each}
  {#if none}
    <label class="model-row">
      <input type="radio" {name} value="" checked={value === ""} {disabled} onchange={() => onchange("")} />
      <span class="model-row__text"><span class="model-row__name">{none}</span></span>
    </label>
  {/if}
</div>

<style>
  /* Drawn like the persona list beside it: hairline-divided rows, the name
     in ink, the cloud's tag as a small grey chip after it (the room's
     metadata style) and the reason a row is off on the same line, in ink. */
  .models {
    display: flex;
    flex-direction: column;
    max-height: 13rem;
    min-width: 0;
    overflow-y: auto;
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--panel);
  }
  .model-row {
    display: flex;
    min-height: 2.5rem;
    align-items: center;
    gap: var(--space-xs);
    padding: var(--space-2xs) var(--space-sm);
    border-bottom: 1px solid var(--border);
    color: var(--ink);
    cursor: pointer;
  }
  .model-row:last-child {
    border-bottom: none;
  }
  .model-row:hover {
    background: var(--accent-soft);
  }
  /* Dimmed, still readable: the name stays ink, the reason says why. */
  .model-row--off {
    opacity: 0.7;
    cursor: default;
  }
  .model-row--off:hover {
    background: none;
  }
  .model-row input {
    flex: none;
    margin: 0;
  }
  .model-row__text {
    display: flex;
    flex: 1;
    min-width: 0;
    flex-wrap: wrap;
    align-items: baseline;
    column-gap: var(--space-xs);
    font-size: 0.875rem;
  }
  .model-row__name {
    color: var(--ink);
  }
  .model-row__tag {
    padding: 0 6px;
    border: 1px solid var(--border);
    border-radius: var(--radius-pill);
    color: var(--muted);
    font-size: 0.68rem;
    font-weight: 600;
    letter-spacing: 0.06em;
    line-height: 1.5;
    text-transform: uppercase;
  }
  /* The room's default: the same chip in ink, as Recommended is drawn. */
  .model-row__tag--pick {
    background: var(--accent-soft);
    color: var(--ink);
  }
  .model-row__reason {
    color: var(--ink);
    font-size: 0.8rem;
  }
</style>
