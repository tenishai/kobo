<script lang="ts">
  // What a change reaches in this room, said only when it is less than what
  // was approved: nothing at all (the room cannot hold a change to its scope
  // on this target yet), or all but the tools the room keeps closed. One
  // line, with why behind a click. Nothing is drawn when everything opens.
  //
  // The words are the room's own (`reach` on a change of the access answer
  // and on a waiting request of the Review pane; api
  // `admin_integrations.change_reach`). `review` words it for a reviewer who
  // has not approved yet; otherwise it is for a change on the Access tab,
  // where the vendor says once why nothing opens (`notes` false).
  import type { ChangeReachBody } from "../lib/api";

  let {
    reach,
    review = false,
    notes = true,
  }: {
    reach: ChangeReachBody | null | undefined;
    review?: boolean;
    /** Whether to offer the room's note on why nothing opens here. */
    notes?: boolean;
  } = $props();

  const closed = $derived(reach?.closed ?? []);
  const tools = $derived(closed.map((c) => c.tool).join(", "));
  const line = $derived.by(() => {
    if (!reach) return "";
    if (!reach.held) return review ? "Approving this opens nothing in this room yet." : "Not open in this room yet.";
    if (closed.length === 0) return "";
    return review ? `In this room it would not open: ${tools}.` : `Not open in this room yet: ${tools}.`;
  });
  /** Why, once for each reason: the tools it is the reason for, then the reason. */
  const whys = $derived.by(() => {
    if (!reach) return [];
    if (!reach.held) return notes ? reach.notes : [];
    const by = new Map<string, string[]>();
    for (const c of closed) by.set(c.why, [...(by.get(c.why) ?? []), c.tool]);
    return [...by].map(([why, names]) => (by.size > 1 ? `${names.join(", ")}: ${why}` : why));
  });
</script>

{#if line}
  <div class="reach" role="note">
    <span class="reach__line">{line}</span>
    {#if whys.length > 0}
      <details class="reach__why">
        <summary>Why</summary>
        {#each whys as why (why)}<p class="reach__words">{why}</p>{/each}
      </details>
    {/if}
  </div>
{/if}

<style>
  .reach { display: flex; min-width: 0; flex-direction: column; gap: 0.15rem; color: var(--ink); font-size: 0.85rem; line-height: 1.45; }
  .reach__line { font-weight: 600; overflow-wrap: anywhere; }
  .reach__why > summary { width: fit-content; cursor: pointer; }
  .reach__words { margin: 0.15rem 0 0; max-width: 60rem; }
</style>
