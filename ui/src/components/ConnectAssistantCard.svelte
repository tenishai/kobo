<script lang="ts">
  // Where a person's own assistant connects to this room, read from
  // `GET /api/mcp/connection`: the address, the one command for Claude Code
  // and what to do in any other assistant. The room decides how it serves
  // assistants from how it knows its people, so the card shows what the
  // room answers and adds nothing of its own. A room that does not serve
  // assistants, or serves them only on the computer it runs on while this
  // page is open somewhere else, sends no address, and the card says why.
  //
  // Shown in the guide's "From your own assistant" section and when the
  // first-run setup has finished. It is an extra on both pages, so while it
  // loads, or if the room cannot answer, it shows nothing.
  import { createQuery } from "@tanstack/svelte-query";
  import { mcpConnectionQuery } from "../lib/queries";

  const connection = createQuery(() => mcpConnectionQuery());

  let copied = $state<"" | "address" | "command">("");

  async function copy(what: "address" | "command", text: string): Promise<void> {
    try {
      await navigator.clipboard.writeText(text);
      copied = what;
      setTimeout(() => {
        if (copied === what) copied = "";
      }, 1500);
    } catch {
      copied = "";
    }
  }
</script>

{#if connection.data}
  {@const found = connection.data}
  <section class="assistant" aria-labelledby="assistant-title">
    <h2 id="assistant-title" class="assistant__title">Connect your assistant</h2>
    <p class="assistant__note">{found.note}</p>
    {#if found.url && found.command}
      <div class="assistant__row">
        <span class="assistant__label">Address</span>
        <code class="assistant__value">{found.url}</code>
        <button type="button" class="btn" aria-label="Copy the address" onclick={() => copy("address", found.url ?? "")}>
          {copied === "address" ? "Copied" : "Copy"}
        </button>
      </div>
      <div class="assistant__row">
        <span class="assistant__label">In Claude Code, run this once</span>
        <code class="assistant__value">{found.command}</code>
        <button type="button" class="btn" aria-label="Copy the command" onclick={() => copy("command", found.command ?? "")}>
          {copied === "command" ? "Copied" : "Copy"}
        </button>
      </div>
      <p class="assistant__note">In any other assistant, add a remote MCP server with this address.</p>
    {/if}
  </section>
{/if}

<style>
  .assistant {
    display: flex;
    max-width: 42rem;
    flex-direction: column;
    gap: var(--space-sm);
    padding: var(--space-md);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--accent-soft);
    color: var(--ink);
  }

  .assistant__title {
    margin: 0;
    font-size: 1rem;
    font-weight: 600;
  }

  .assistant__note {
    margin: 0;
    font-size: 0.9rem;
    line-height: 1.5;
  }

  /* The label on its own line, then the value and its button side by side. */
  .assistant__row {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    align-items: center;
    gap: var(--space-2xs) var(--space-sm);
  }

  .assistant__label {
    grid-column: 1 / -1;
    font-size: 0.8rem;
    font-weight: 600;
  }

  .assistant__value {
    padding: 0.4rem 0.6rem;
    overflow-x: auto;
    border: 1px solid var(--border);
    border-radius: 0.35rem;
    background: var(--panel);
    font-size: 0.85rem;
    white-space: nowrap;
    user-select: all;
  }
</style>
