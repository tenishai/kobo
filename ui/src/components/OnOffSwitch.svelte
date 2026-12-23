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
    word = null,
    neutral = false,
  }: {
    checked: boolean;
    onchange: (on: boolean) => void;
    /** What the switch turns on and off, for a screen reader. */
    label: string;
    disabled?: boolean;
    /** A change is on its way: the switch is held and the word says so. */
    pending?: boolean;
    /** The word beside the switch when it is neither plainly on nor off:
     * "Part", "Pending review". Null says On or Off. */
    word?: string | null;
    /** Neither plainly on nor off (part of it, or a request waits): the track is not coloured. */
    neutral?: boolean;
  } = $props();
</script>

<span class="onoff">
  <Switch
    tone={neutral ? "default" : "state"}
    aria-label={label}
    disabled={disabled || pending}
    bind:checked={() => checked, (on) => onchange(on)}
  />
  <span class="onoff__word" aria-hidden={word ? undefined : "true"}>{pending ? "Saving…" : (word ?? (checked ? "On" : "Off"))}</span>
</span>

<style>
  .onoff {
    display: inline-flex;
    flex: none;
    align-items: center;
    gap: var(--space-xs);
  }

  .onoff__word {
    /* A list of switches sets one width for the word, so the switches line up. */
    min-width: var(--onoff-word, 1.6rem);
    color: var(--ink);
    font-size: 0.875rem;
    font-weight: 600;
  }
</style>
