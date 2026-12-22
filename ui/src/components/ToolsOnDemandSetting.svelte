<script lang="ts">
  // The Tools on demand row of an agent's Model and runtime section: one
  // switch, on for every agent until its owner turns it off. On, the agent
  // is sent a service's tools only when a task needs them. The switch shows
  // what is true of the agent now, so on a runtime too old for it the switch
  // is held at Off and the line says what to do; the agent comes back from
  // the runtime update with it on. A change is one commit to the agent's
  // files and one restart. Anyone else who can see the agent reads the word.
  import { createMutation, useQueryClient } from "@tanstack/svelte-query";
  import OnOffSwitch from "./OnOffSwitch.svelte";
  import { errorMessage, type AgentToolsOnDemand } from "../lib/api";
  import { setAgentToolsOnDemandMutation } from "../lib/queries";
  import { toast } from "../lib/toast.svelte";

  let {
    agentName,
    setting,
    canEdit = false,
    frozen = false,
  }: { agentName: string; setting: AgentToolsOnDemand; canEdit?: boolean; frozen?: boolean } = $props();

  const queryClient = useQueryClient();
  // svelte-ignore state_referenced_locally
  const put = createMutation(() => setAgentToolsOnDemandMutation(queryClient, agentName));

  // Held: something other than the switch keeps it off.
  const held = $derived(setting.off !== null);
  const on = $derived(setting.on && !held);

  function change(next: boolean): void {
    if (put.isPending) return;
    put.mutate(next, {
      onSuccess: (out) => {
        toast.success(
          next ? "Tools on demand is on" : "Tools on demand is off",
          out.restarting ? `${agentName} restarts once with it.` : `${agentName} did not have to restart.`,
        );
      },
      onError: (err: unknown) => toast.error("Could not save", errorMessage(err, "Try again.")),
    });
  }
</script>

<div class="ondemand">
  {#if canEdit}
    <OnOffSwitch
      checked={on}
      label="Tools on demand"
      disabled={frozen || held}
      pending={put.isPending}
      onchange={change}
    />
  {:else}
    <span class="ondemand__state">{on ? "On" : "Off"}</span>
  {/if}
</div>
<!-- One line under the switch, the most pressing one. -->
{#if setting.off === "runtime"}
  <p class="ondemand__help">Off for now. Update the runtime to {setting.min_runtime} or later first.</p>
{:else if setting.off === "engine"}
  <p class="ondemand__help">Off for now. This agent runs on another engine, which lists its own tools.</p>
{:else if setting.in_force === false}
  <p class="ondemand__help">Not in force yet. The agent restarts with it.</p>
{:else}
  <p class="ondemand__help">Sends a service's tools only when a task needs them, so requests are smaller.</p>
{/if}

<style>
  .ondemand { display: flex; align-items: center; }
  .ondemand__state { color: var(--ink); font-size: 0.875rem; font-weight: 600; }
  .ondemand__help { margin: 0; color: var(--ink); font-size: 0.85rem; }
</style>
