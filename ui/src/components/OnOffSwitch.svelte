<script lang="ts">
  // An on/off setting: the switch, green when on and red when off, with the
  // word beside it so colour is never the only signal. The switch shows what
  // the room holds, never a guess: a press calls `onchange` and the switch
  // moves when `checked` does, so a change that fails leaves it where it was.
  import { Switch } from "$lib/components/ui/switch";

  let {
    checked,
    onchange,
    label,
    disabled = false,
    pending = false,
  }: {
    checked: boolean;
    onchange: (on: boolean) => void;
    /** What the switch turns on and off, for a screen reader. */
    label: string;
    disabled?: boolean;
    /** A change is on its way: the switch is held and the word says so. */
    pending?: boolean;
  } = $props();
</script>

<span class="onoff">
  <Switch
    tone="state"
    aria-label={label}
    disabled={disabled || pending}
    bind:checked={() => checked, (on) => onchange(on)}
  />
  <span class="onoff__word" aria-hidden="true">{pending ? "Saving…" : checked ? "On" : "Off"}</span>
</span>

<style>
  .onoff {
    display: inline-flex;
    flex: none;
    align-items: center;
    gap: var(--space-xs);
  }

  .onoff__word {
    min-width: 1.6rem;
    color: var(--ink);
    font-size: 0.875rem;
    font-weight: 600;
  }
</style>
