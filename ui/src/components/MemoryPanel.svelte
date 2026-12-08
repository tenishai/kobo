<script lang="ts">
  // What a deployed agent knows from the start (`bundle/knowledge/*.md` in
  // its repo, P2b), plus — in the "Teach from a file" subsection below —
  // one-shot uploads for the agent to learn from once (`bundle/intake/*.md`
  // in its repo -- the fast-memory-lane's unconditional filename gate,
  // `kobo_api.main._INTAKE_FAST_LANE_FILENAME_RE`, refuses anything else
  // before an upload ever reaches the archive lane's own looser `.txt`-
  // admitting `kobo_api.intake.INTAKE_FILENAME_RE`, so `.md` is the only
  // extension that can actually succeed here now): a runtime seeder
  // ingests these into the agent's actual memory exactly once, at boot (a
  // later task); this
  // subsection is only the upload/list/remove plumbing, plus showing each
  // file's pending/ingested status (derived fresh from git ancestry by the
  // server on every list call — see `kobo_api.intake.list_intake`'s
  // docstring). Both halves are always mounted inside their own tabpanel
  // (AgentDetail) regardless of the agent's status — the server gates the
  // actual mutations until `status === "ready"` (a 409 otherwise), and
  // AgentDetail disables the Memory tab TRIGGER for every other non-frozen
  // status so that gate is never reached by clicking in from here; the
  // `frozen` prop (destroying/destroy_failed) disables this panel's own
  // controls instead, since destruction leaves the tab itself clickable.
  // Every save/delete/upload here is delivered through a rebuild the user
  // never sees or names: copy speaks only of saving/teaching changes and
  // the agent picking them up, never
  // "commit"/"deploy"/"build"/"repo"/"sha"/"pipeline".
  //
  // One shared `Modal` instance drives edit, add, and delete for knowledge
  // files — which of the three (and which file, for edit/delete) lives in
  // `target`; the textarea/filename fields are separate top-level state so
  // "Back to editing" can return to them without losing what was typed, and
  // so the add-mode name field survives the review round trip.
  //
  // Unlike the knowledge list, there's no edit affordance for an intake
  // file — it's either not-yet-uploaded or already sitting in the repo
  // waiting on the seeder, so "editing" it would just be a second upload
  // under the same name. So the upload form is a plain inline form (closer
  // to SlackPanel's inline steps than the knowledge modal), and the intake
  // subsection gets its own, second `Modal` instance for exactly one thing:
  // confirming a remove.
  //
  // Delivery-chip reactivity: `deliveryQuery(name, sha)` needs a *new* query
  // (not just new data on the same one) every time `sha` changes, so a save
  // that lands while an earlier one is still "delivering" doesn't keep
  // polling the stale target. The installed @tanstack/svelte-query adapter
  // (5.90.2, see node_modules/@tanstack/svelte-query/dist/createBaseQuery.js)
  // only re-derives a query's options from an actual Svelte store — it
  // checks `isSvelteStore(options)` and otherwise freezes whatever was
  // passed at mount time, so a `$derived`-computed options object (a plain
  // value, not a store) would never refresh after the first sha. A classic
  // `writable`/`derived` pair is the version-correct equivalent of "local
  // reactive state driving the query" here: `deliverySha` is still owned by
  // this component and still read with the same `$name` syntax as a rune
  // would be in the markup below, it just comes from svelte/store instead
  // of `$state` so `createQuery` actually notices when it changes.
  //
  // There's exactly one chip in this panel, shared by every mutation below
  // — knowledge save, knowledge delete, and intake upload alike, the same
  // pattern SkillsPanel uses across its own three mutations: `deliveryQuery`
  // is sha-generic, so whichever flow's mutation resolves most recently just
  // calls `beginDelivery(result.sha)` and the chip tracks that sha exactly
  // as if this panel only ever did one kind of thing.
  //
  // Instant lane (knowledge saves/deletes and intake uploads all ride the
  // fast lane now, `kobo_api.main`'s knowledge/upload_intake routes): a
  // relay that lands returns `{"mode": "instant"}` with NO `sha` at all --
  // there is nothing to poll `deliveryQuery` for, since the write already
  // happened live, not through a rebuild. `handleWriteResult` below is
  // every one of those three call sites' shared landing point: `"instant"`
  // flashes `instantNotice` (the SAME "Changes are in place" copy the
  // polled chip ends on, just shown immediately instead of arrived-at),
  // anything else falls through to `beginDelivery` exactly as before. Same
  // shape TeachModal's own `mode === "instant"` branch already takes for
  // the identical response contract on `POST .../teach`.
  import { createMutation, createQuery, useQueryClient } from "@tanstack/svelte-query";
  import { derived, writable } from "svelte/store";
  import ErrorState from "./ErrorState.svelte";
  import Modal from "./Modal.svelte";
  import Skeleton from "./Skeleton.svelte";
  import {
    errorMessage,
    type AgentMemory,
    type IntakeFile,
    type KnowledgeFile,
  } from "../lib/api";
  import { lineDiff, type DiffLine } from "../lib/diff";
  import {
    deleteIntakeMutation,
    deleteKnowledgeMutation,
    deliveryQuery,
    intakeQuery,
    knowledgeQuery,
    saveKnowledgeMutation,
    setAgentMemoryMutation,
    uploadIntakeMutation,
  } from "../lib/queries";
  import { toast } from "../lib/toast.svelte";

  let {
    agentName,
    frozen = false,
    memory = undefined,
    canChangeMemory = false,
  }: {
    agentName: string;
    frozen?: boolean;
    /** Memory in conversation (issue #615): `AgentDetail.memory`. Absent on
     * an older server, and then the row below is not shown. */
    memory?: AgentMemory;
    /** Whether the switch is this caller's to press: the agent's owner or
     * an operator. The route's own gate stays the real enforcement. */
    canChangeMemory?: boolean;
  } = $props();

  const queryClient = useQueryClient();
  // svelte-ignore state_referenced_locally
  const setMemory = createMutation(() => setAgentMemoryMutation(queryClient, agentName));

  function handleSetMemory(on: boolean): void {
    if (setMemory.isPending) {
      return;
    }
    setMemory.mutate(on, {
      onSuccess: (result) => {
        const when = result.applied_now ? "restarts with the change now" : "has the change in a few minutes";
        toast.success(
          on ? "Memory in conversation is on" : "Memory in conversation is off",
          `${agentName} ${when}.`,
        );
      },
      onError: (err: unknown) => {
        toast.error("Couldn't change that", errorMessage(err, "Try again."));
      },
    });
  }
  // `agentName` is read once here rather than tracked reactively: same
  // reasoning as ChatPanel's `chatMutation(agentName)` — AgentDetail (the
  // only caller) remounts this component via `{#key route.name}` whenever
  // the routed agent changes, so this prop is fixed for the component's
  // entire lifetime.
  // svelte-ignore state_referenced_locally
  const knowledge = createQuery(() => (knowledgeQuery(agentName)));
  // svelte-ignore state_referenced_locally
  const saveMutation = createMutation(() => (saveKnowledgeMutation(queryClient, agentName)));
  // svelte-ignore state_referenced_locally
  const deleteMutation = createMutation(() => (deleteKnowledgeMutation(queryClient, agentName)));
  // svelte-ignore state_referenced_locally
  const intake = createQuery(() => (intakeQuery(agentName)));
  // svelte-ignore state_referenced_locally
  const uploadMutation = createMutation(() => (uploadIntakeMutation(queryClient, agentName)));
  // svelte-ignore state_referenced_locally
  const intakeDeleteMutation = createMutation(() => (deleteIntakeMutation(queryClient, agentName)));

  // --- Delivery chip (shared by knowledge save/delete and intake upload) --

  // How long the "Changes are in place" chip stays up before it clears on
  // its own — see the module doc comment above for why this is a plain
  // store rather than `$state`.
  const DELIVERED_CLEAR_MS = 5000;

  let deliverySha = $state<string | null>(null);
  const delivery = createQuery(() => (deliveryQuery(agentName, deliverySha)));

  // Handle of the pending "clear the chip" timeout, if any. Not reactive
  // state on purpose — it's bookkeeping for `beginDelivery`/the effect
  // below, not something the template renders.
  let clearTimer: ReturnType<typeof setTimeout> | undefined;

  /** Start tracking a new save/delete/upload's delivery, replacing whatever
   * was being tracked before. Clears any pending "fade the chip" timer first
   * so a change that lands while an earlier one's chip is winding down
   * can't have its own fresh chip yanked away by a timer that belonged to
   * the old sha. */
  function beginDelivery(sha: string): void {
    if (clearTimer !== undefined) {
      clearTimeout(clearTimer);
      clearTimer = undefined;
    }
    deliverySha = sha;
  }

  $effect(() => {
    if (delivery.data?.state !== "delivered") {
      return;
    }
    clearTimer = setTimeout(() => {
      deliverySha = null;
      clearTimer = undefined;
    }, DELIVERED_CLEAR_MS);
    return () => {
      if (clearTimer !== undefined) {
        clearTimeout(clearTimer);
        clearTimer = undefined;
      }
    };
  });

  // Instant lane: a fast-lane write already landed live, so there is no
  // sha to poll `deliveryQuery` for at all (see the module doc comment
  // above). `instantNotice` flashes the exact same "in place" copy the
  // polled chip ends on, for the same `DELIVERED_CLEAR_MS` window, but
  // shown immediately rather than arrived at through polling -- plain
  // `$state`, not a store, since nothing here drives a query the way
  // `deliverySha` does.
  let instantNotice = $state(false);
  let instantNoticeTimer: ReturnType<typeof setTimeout> | undefined;

  function showInstantNotice(): void {
    if (instantNoticeTimer !== undefined) {
      clearTimeout(instantNoticeTimer);
    }
    instantNotice = true;
    instantNoticeTimer = setTimeout(() => {
      instantNotice = false;
      instantNoticeTimer = undefined;
    }, DELIVERED_CLEAR_MS);
  }

  /** Every knowledge-save/knowledge-delete/intake-upload `onSuccess` lands
   * here instead of calling `beginDelivery` directly: `mode: "instant"`
   * (no `sha` at all) flashes `instantNotice`; anything else (the archive
   * lane, or an older server that never sent `mode`) falls through to
   * `beginDelivery` exactly as before this fast lane existed. */
  function handleWriteResult(result: { sha?: string; mode?: string }): void {
    if (result.mode === "instant") {
      showInstantNotice();
      return;
    }
    if (result.sha !== undefined) {
      beginDelivery(result.sha);
    }
  }

  type DeliveryView = { tone: "pending" | "ok" | "fail"; text: string };

  const deliveryView = $derived.by((): DeliveryView => {
    if (delivery.isError) {
      return {
        tone: "fail",
        text: errorMessage(delivery.error, "Couldn't check on your changes."),
      };
    }
    const data = delivery.data;
    if (data === undefined) {
      return { tone: "pending", text: "Delivering changes…" };
    }
    if (data.state === "delivered") {
      return { tone: "ok", text: "Changes are in place" };
    }
    if (data.state === "failed") {
      return {
        tone: "fail",
        text: errorMessage(
          data.detail !== null ? new Error(data.detail) : undefined,
          "Something went wrong. Try saving again.",
        ),
      };
    }
    // "building" | "rolling", or any state this code doesn't recognize yet —
    // treated the same as still-in-progress, never claiming success or
    // failure it can't back up (mirrors status.ts's agentTone/stepTone
    // fallback convention).
    return { tone: "pending", text: "Delivering changes…" };
  });

  // The "Teach from a file" disclosure. Shut on arrival: uploading a file
  // is the occasional errand, not the reason anyone opens this tab, and a
  // three-field form standing open reads as work waiting to be done.
  let teachOpen = $state(false);

  // --- Modal: edit / add / delete (knowledge files) -----------------------

  type Target =
    | { kind: "edit"; file: KnowledgeFile }
    | { kind: "add" }
    | { kind: "delete"; file: KnowledgeFile };

  let target = $state<Target | null>(null);
  let content = $state("");
  let filename = $state("");
  let reviewing = $state(false);
  let modalError = $state<string | null>(null);

  // Above this many (before-lines × after-lines) cells, the LCS table in
  // diff.ts's O(n·m) algorithm gets expensive enough that it's not worth
  // paying for a preview the user is about to skim past anyway.
  const DIFF_LINE_PRODUCT_LIMIT = 1_000_000;

  /** Line count under diff.ts's own convention: an empty string is zero
   * lines, not one (see diff.ts's `splitLines`). This only estimates the
   * cost of a diff for the guard below — it doesn't compute one. */
  function lineCount(text: string): number {
    return text === "" ? 0 : text.split("\n").length;
  }

  function displayName(fullName: string): string {
    return fullName.endsWith(".md") ? fullName.slice(0, -3) : fullName;
  }

  function firstLine(fileContent: string): string {
    const newlineIndex = fileContent.indexOf("\n");
    const line = newlineIndex === -1 ? fileContent : fileContent.slice(0, newlineIndex);
    return line.length > 0 ? line : "No preview yet.";
  }

  function diffMarker(kind: DiffLine["kind"]): string {
    switch (kind) {
      case "added":
        return "+ ";
      case "removed":
        return "− ";
      default:
        return "  ";
    }
  }

  function openEdit(file: KnowledgeFile): void {
    target = { kind: "edit", file };
    content = file.content;
    filename = "";
    reviewing = false;
    modalError = null;
  }

  function openAdd(): void {
    target = { kind: "add" };
    content = "";
    filename = "";
    reviewing = false;
    modalError = null;
  }

  function openDelete(file: KnowledgeFile): void {
    target = { kind: "delete", file };
    modalError = null;
  }

  function closeModal(): void {
    target = null;
    content = "";
    filename = "";
    reviewing = false;
    modalError = null;
  }

  function backToEditing(): void {
    reviewing = false;
    modalError = null;
  }

  const originalContent = $derived(target?.kind === "edit" ? target.file.content : "");
  const contentUnchanged = $derived(content === originalContent);

  const filenameError = $derived.by((): string | null => {
    if (target?.kind !== "add") {
      return null;
    }
    if (filename.length === 0) {
      return null; // nothing to say about an empty field yet
    }
    if (filename.length > 40) {
      return "Use 1-40 characters.";
    }
    if (!/^[a-z0-9-]+$/.test(filename)) {
      return "Use lowercase letters, numbers, and hyphens only.";
    }
    if (!/^[a-z]/.test(filename)) {
      return "Must start with a letter.";
    }
    if (knowledge.data?.some((file) => file.name === `${filename}.md`)) {
      return "There's already a memory file with this name.";
    }
    return null;
  });

  const canReview = $derived.by((): boolean => {
    if (target === null || target.kind === "delete") {
      return false;
    }
    if (content.trim().length === 0 || contentUnchanged) {
      return false;
    }
    if (target.kind === "add" && (filename.length === 0 || filenameError !== null)) {
      return false;
    }
    return true;
  });

  const diffTooLarge = $derived(
    lineCount(originalContent) * lineCount(content) > DIFF_LINE_PRODUCT_LIMIT,
  );

  const diffLines = $derived.by((): DiffLine[] => {
    if (!reviewing || diffTooLarge) {
      return [];
    }
    return lineDiff(originalContent, content);
  });

  const modalTitle = $derived.by((): string | undefined => {
    if (target === null) {
      return undefined;
    }
    if (target.kind === "add") {
      return "Add memory";
    }
    if (target.kind === "delete") {
      return `Remove ${displayName(target.file.name)}`;
    }
    return `Edit ${displayName(target.file.name)}`;
  });

  function handleSave(): void {
    if (target === null || target.kind === "delete") {
      return;
    }
    const targetFilename = target.kind === "edit" ? target.file.name : `${filename}.md`;
    modalError = null;
    saveMutation.mutate(
      { filename: targetFilename, content },
      {
        onSuccess: (result) => {
          handleWriteResult(result);
          closeModal();
        },
        onError: (err: unknown) => {
          modalError = errorMessage(err, "Couldn't save. Try again.");
        },
      },
    );
  }

  function handleDelete(): void {
    if (target?.kind !== "delete") {
      return;
    }
    const targetFilename = target.file.name;
    modalError = null;
    deleteMutation.mutate(targetFilename, {
      onSuccess: (result) => {
        handleWriteResult(result);
        closeModal();
      },
      onError: (err: unknown) => {
        modalError = errorMessage(err, "Couldn't remove it. Try again.");
      },
    });
  }

  // --- Teach from a file: upload form --------------------------------------

  // Matches the server's `INTAKE_MAX_BYTES` (`kobo_api.intake`) exactly —
  // this is a client-side guard so an oversized paste is caught before the
  // round trip, not a separate rule of its own.
  const INTAKE_MAX_BYTES = 262_144;

  // Mirrors the fast lane's own unconditional gate, `kobo_api.main.
  // _INTAKE_FAST_LANE_FILENAME_RE`, not the looser (and, since that gate
  // runs first and always, now effectively unreachable) `.txt`-admitting
  // `kobo_api.intake.INTAKE_FILENAME_RE`: a lowercase letter or digit,
  // then lowercase/digit/hyphen (40 chars max), ending in .md only.
  const INTAKE_FILENAME_RE = /^[a-z0-9][a-z0-9-]{0,39}\.md$/;

  let intakeFilename = $state("");
  let intakeContent = $state("");
  let uploadError = $state<string | null>(null);
  let fileReadError = $state<string | null>(null);

  const intakeContentBytes = $derived(new TextEncoder().encode(intakeContent).length);
  const intakeContentTooLarge = $derived(intakeContentBytes > INTAKE_MAX_BYTES);

  const intakeFilenameError = $derived.by((): string | null => {
    if (intakeFilename.length === 0) {
      return null; // nothing to say about an empty field yet
    }
    if (!INTAKE_FILENAME_RE.test(intakeFilename)) {
      return "Use lowercase letters, numbers, and hyphens, ending in .md.";
    }
    return null;
  });

  const intakeFilenameMatch = $derived.by((): IntakeFile | null => {
    if (intakeFilename.length === 0 || !INTAKE_FILENAME_RE.test(intakeFilename)) {
      return null;
    }
    const match = intake.data?.find((file) => file.name === intakeFilename);
    return match ?? null;
  });

  const canUpload = $derived.by((): boolean => {
    if (uploadMutation.isPending) {
      return false;
    }
    if (intakeFilename.length === 0 || intakeFilenameError !== null) {
      return false;
    }
    if (intakeContent.trim().length === 0 || intakeContentTooLarge) {
      return false;
    }
    return true;
  });

  /** Human-readable size for a row's `content_bytes` — plain "1.2 KB"/"48 B"
   * style, no jargon, matching the plain tone of the rest of this panel's
   * copy. */
  function humanSize(bytes: number): string {
    if (bytes < 1024) {
      return `${bytes} B`;
    }
    const kb = bytes / 1024;
    if (kb < 1024) {
      return `${kb.toFixed(kb < 10 ? 1 : 0)} KB`;
    }
    return `${(kb / 1024).toFixed(1)} MB`;
  }

  function handleFileSelect(event: Event): void {
    const input = event.currentTarget as HTMLInputElement;
    const file = input.files?.[0];
    if (!file) {
      return;
    }
    fileReadError = null;
    const reader = new FileReader();
    reader.onload = (e) => {
      try {
        const text = e.target?.result as string;
        intakeContent = text;
        // Extract lowercased basename without extension, then append original extension
        const withoutExt = file.name.lastIndexOf(".")
          ? file.name.slice(0, file.name.lastIndexOf("."))
          : file.name;
        const ext = file.name.slice(withoutExt.length);
        intakeFilename = (withoutExt + ext).toLowerCase();
      } catch {
        fileReadError = "Couldn't read this file. Try another.";
      }
    };
    reader.onerror = () => {
      fileReadError = "Couldn't read this file. Try another.";
    };
    reader.readAsText(file);
  }

  function handleUpload(event: SubmitEvent): void {
    event.preventDefault();
    if (!canUpload) {
      return;
    }
    uploadError = null;
    uploadMutation.mutate(
      { filename: intakeFilename, content: intakeContent },
      {
        onSuccess: (result) => {
          handleWriteResult(result);
          intakeFilename = "";
          intakeContent = "";
        },
        onError: (err: unknown) => {
          uploadError = errorMessage(err, "Couldn't upload this file. Try again.");
        },
      },
    );
  }

  // --- Teach from a file: remove (confirm modal + success flash) ----------

  let removeTarget = $state<IntakeFile | null>(null);
  let removeError = $state<string | null>(null);
  let removeNote = $state<string | null>(null);
  let removeNoteTimer: ReturnType<typeof setTimeout> | undefined;

  function openRemove(file: IntakeFile): void {
    if (file.status !== "ingested") {
      return; // Remove is only ever enabled once a file is ingested
    }
    removeTarget = file;
    removeError = null;
  }

  function closeRemove(): void {
    removeTarget = null;
    removeError = null;
  }

  function handleRemove(): void {
    if (removeTarget === null) {
      return;
    }
    const targetName = removeTarget.name;
    removeError = null;
    intakeDeleteMutation.mutate(targetName, {
      onSuccess: (result) => {
        if (removeNoteTimer !== undefined) {
          clearTimeout(removeNoteTimer);
        }
        removeNote = result.note;
        removeNoteTimer = setTimeout(() => {
          removeNote = null;
          removeNoteTimer = undefined;
        }, DELIVERED_CLEAR_MS);
        closeRemove();
      },
      onError: (err: unknown) => {
        removeError = errorMessage(err, "Couldn't remove it. Try again.");
      },
    });
  }

  // --- Teach from a file: row condensation + taught-notes grouping --------
  //
  // The operator's ruling on this list: every chat teach archives a file
  // here (Task 1/2's "Teach this" gesture), so it grows constantly, and a
  // full stacked card per file reads as "a never ending memory card list...
  // bulky and takes up a lot of room for something that is most likely
  // going to happen a lot." Two changes address that without touching the
  // intake contract itself:
  //
  //   - each file renders as a single condensed row (name, size, status
  //     chip, Remove) instead of a stacked multi-line card;
  //   - a row whose filename matches the taught-note convention this
  //     room's own server emits (`chat-<8-digit date>-<slug>.md`, see
  //     `kobo_api.teach.note_filename`) collects under a "Taught notes (N)"
  //     section that starts collapsed. The archive copy isn't the memory
  //     itself -- the explainer above already says the learning stays even
  //     after the file goes away -- so there's rarely a reason to look at
  //     these once uploaded. A file that doesn't match this convention (an
  //     upload like warden-field-notes.md) always shows above the group,
  //     ungrouped, never folded away.
  //
  // `list_intake` (kobo_api.intake) returns files sorted by name ascending
  // -- for the date-prefixed taught-note convention that reads oldest-
  // first, and it's the only ordering an arbitrary upload's own name gives
  // us either. Reversing whatever this component receives, once, before
  // splitting it into the two groups below is enough to make both read
  // newest-first without `IntakeFile` needing a real timestamp field.
  const CHAT_NOTE_RE = /^chat-\d{8}-.*\.md$/;

  const orderedIntakeFiles = $derived([...(intake.data ?? [])].reverse());
  const otherIntakeFiles = $derived(
    orderedIntakeFiles.filter((file) => !CHAT_NOTE_RE.test(file.name)),
  );
  const taughtIntakeFiles = $derived(
    orderedIntakeFiles.filter((file) => CHAT_NOTE_RE.test(file.name)),
  );

  // Local to this mount only -- resetting closed on remount (a fresh visit
  // to the tab) is fine, there's no state worth preserving across it.
  let taughtExpanded = $state(false);

  function toggleTaught(): void {
    taughtExpanded = !taughtExpanded;
  }

  // How many characters of a filename's tail (including its extension)
  // stay fixed in place while the rest ellipsizes -- the CSS pairing that
  // reads this (`.intake-row__name-head`/`-tail`) is what turns this into a
  // middle truncation at narrow widths ("chat-2026082…-notes.md") instead
  // of plain end-truncation, which would hide the extension first.
  const NAME_TAIL_CHARS = 14;

  function splitFilenameForDisplay(name: string): { head: string; tail: string } {
    if (name.length <= NAME_TAIL_CHARS) {
      return { head: "", tail: name };
    }
    return {
      head: name.slice(0, name.length - NAME_TAIL_CHARS),
      tail: name.slice(-NAME_TAIL_CHARS),
    };
  }
</script>

<section class="panel" aria-labelledby="memory-panel-heading">
  <div class="panel__header">
    <h2 id="memory-panel-heading" class="panel__heading">Memory</h2>
    {#if memory?.on}
      <p class="panel__lead">
        Your agent keeps memory in conversation. Say "remember that" in chat and it saves it. It
        also keeps what matters from what people tell it, and looks up what it knows when it
        answers. File uploads here still work.
      </p>
    {:else}
      <p class="panel__lead">
        Your agent remembers what you teach it, through Teach this in chat or file uploads here. It
        also keeps what colleague agents tell it, with provenance and cross-checking. It does not yet
        learn on its own from ordinary conversation.
      </p>
    {/if}
  </div>

  {#if memory}
    <div class="memory-switch">
      <div class="memory-switch__text">
        <span class="memory-switch__label">
          Memory in conversation: {memory.on ? "on" : "off"}
        </span>
        {#if memory.on}
          <span class="memory-switch__help">
            Nothing waits for your approval. Turn it off to go back to Teach this and Learnings.
            It then stays off until you turn it on again.
          </span>
        {:else if memory.available}
          <span class="memory-switch__help">
            On, the agent saves what people ask it to remember and learns from its conversations
            on its own. Teach this and Learnings go away, since nothing waits for approval.
          </span>
        {:else if memory.with_update}
          <span class="memory-switch__help">
            Comes on by itself with the runtime update. Update the runtime under Model and
            runtime, and the agent restarts once with both.
          </span>
        {:else}
          <span class="memory-switch__help">
            Needs runtime {memory.needs_runtime} or newer. Update the runtime under Model and
            runtime first.
          </span>
        {/if}
      </div>
      {#if canChangeMemory && (memory.on || memory.available)}
        <button
          type="button"
          class="btn"
          disabled={frozen || setMemory.isPending}
          onclick={() => handleSetMemory(!memory.on)}
        >
          {setMemory.isPending ? "Saving…" : memory.on ? "Turn off" : "Turn on"}
        </button>
      {/if}
    </div>
  {/if}

  <!-- The disclosure stays usable while frozen: it reveals a form, it
       changes nothing. Everything inside it is dead. -->
  <div class="panel__toolbar">
    <div class="panel__tools">
      <button type="button" class="btn" disabled={frozen} onclick={openAdd}>+ Memory</button>
      <button
        type="button"
        class="btn"
        aria-expanded={teachOpen}
        onclick={() => (teachOpen = !teachOpen)}
      >
        Teach from a file
      </button>
    </div>
  </div>

  {#if teachOpen}
    <div class="panel__drawer intake-panel">
      <p class="panel__note">
        Drop in notes or docs for your agent to learn once. The file can go away afterward, the
        learning stays.
      </p>

      <form class="intake-form" onsubmit={handleUpload}>
      <div class="intake-form__field">
        <label class="intake-form__label" for="intake-file">Choose file</label>
        <div class="intake-form__file-row">
          <input
            id="intake-file"
            class="intake-form__file-input"
            type="file"
            accept=".md"
            onchange={handleFileSelect}
            aria-describedby="intake-file-status"
            disabled={frozen}
          />
          <div id="intake-file-status">
            {#if fileReadError}
              <p class="intake-form__status intake-form__status--error" role="alert">
                {fileReadError}
              </p>
            {/if}
          </div>
        </div>
      </div>

      <div class="intake-form__field">
        <label class="intake-form__label" for="intake-filename">File name</label>
        <input
          id="intake-filename"
          class="intake-form__input"
          type="text"
          bind:value={intakeFilename}
          autocomplete="off"
          spellcheck="false"
          aria-describedby="intake-filename-status"
          aria-invalid={intakeFilenameError !== null}
          disabled={frozen}
        />
        <p class="intake-form__help">lowercase-with-dashes, .md only</p>
        <div id="intake-filename-status">
          {#if intakeFilenameError}
            <p class="intake-form__status intake-form__status--error" role="alert">
              {intakeFilenameError}
            </p>
          {:else if intakeFilenameMatch}
            <p class="intake-form__help">
              {intakeFilenameMatch.status === "ingested"
                ? "Re-uploading under this name teaches your agent again from the new content. What it already learned stays."
                : "This will replace the waiting file before it's learned."}
            </p>
          {/if}
        </div>
      </div>

      <div class="intake-form__field">
        <label class="intake-form__label" for="intake-content">Content</label>
        <textarea
          id="intake-content"
          class="intake-form__textarea"
          bind:value={intakeContent}
          rows="8"
          aria-describedby="intake-content-status"
          disabled={frozen}
        ></textarea>
        <div id="intake-content-status">
          {#if intakeContentTooLarge}
            <p class="intake-form__status intake-form__status--error" role="alert">
              That's too much text. Keep it under 256KB (262,144 bytes).
            </p>
          {:else if intakeContent.trim().length === 0}
            <p class="intake-form__help">Add a bit of text before uploading.</p>
          {/if}
        </div>
      </div>

      {#if uploadError}
        <p class="intake-form__status intake-form__status--error" role="alert">{uploadError}</p>
      {/if}

      <button type="submit" class="btn btn--primary" disabled={frozen || !canUpload}>
        {uploadMutation.isPending ? "Uploading…" : "Upload"}
      </button>
    </form>

    {#snippet intakeRow(file: IntakeFile)}
      {@const parts = splitFilenameForDisplay(file.name)}
      <li class="intake-row">
        <span class="intake-row__name" title={file.name}
          ><span class="intake-row__name-head">{parts.head}</span><span
            class="intake-row__name-tail">{parts.tail}</span
          ></span
        >
        <span class="intake-row__meta">{humanSize(file.content_bytes)}</span>
        <span class="intake-row__status intake-row__status--{file.status}">
          {file.status === "ingested" ? "Ingested" : "Pending"}
        </span>
        <button
          type="button"
          class="intake-row__remove"
          disabled={frozen || file.status !== "ingested"}
          title={file.status !== "ingested"
            ? "Wait for this file to be ingested before removing it."
            : undefined}
          aria-label={`Remove ${file.name}`}
          onclick={() => openRemove(file)}
        >
          Remove
        </button>
      </li>
    {/snippet}

    {#if intake.isPending}
      <Skeleton rows={3} />
    {:else if intake.isError}
      <ErrorState
        message={errorMessage(intake.error, "Couldn't load this agent's files.")}
        onretry={() => intake.refetch()}
      />
    {:else if intake.data.length === 0}
      <p class="panel__note">Nothing here yet. Upload a file for your agent to learn from.</p>
    {:else}
      {#if otherIntakeFiles.length > 0}
        <ul class="intake-panel__list">
          {#each otherIntakeFiles as file (file.name)}
            {@render intakeRow(file)}
          {/each}
        </ul>
      {/if}
      {#if taughtIntakeFiles.length > 0}
        <div class="intake-group">
          <button
            type="button"
            class="intake-group__toggle"
            aria-expanded={taughtExpanded}
            onclick={toggleTaught}
          >
            <span
              class="intake-group__chevron"
              class:intake-group__chevron--open={taughtExpanded}
              aria-hidden="true">&#9656;</span
            >
            <span>Taught notes ({taughtIntakeFiles.length})</span>
          </button>
          {#if taughtExpanded}
            <ul class="intake-panel__list">
              {#each taughtIntakeFiles as file (file.name)}
                {@render intakeRow(file)}
              {/each}
            </ul>
          {/if}
        </div>
      {/if}
    {/if}

    {#if removeNote}
      <p class="intake-panel__note" role="status">{removeNote}</p>
    {/if}
    </div>
  {/if}

  {#if knowledge.isPending}
    <Skeleton rows={3} />
  {:else if knowledge.isError}
    <ErrorState
      message={errorMessage(knowledge.error, "Couldn't load what this agent knows.")}
      onretry={() => knowledge.refetch()}
    />
  {:else}
    <table class="panel__table">
      <thead>
        <tr>
          <th scope="col" class="memory-panel__col-name">Memory</th>
          <th scope="col">What it says</th>
          <th scope="col" class="memory-panel__col-action">
            <span class="panel__sr">Remove</span>
          </th>
        </tr>
      </thead>
      <tbody>
        {#if knowledge.data.length === 0}
          <tr>
            <td class="panel__empty" colspan="3">
              Nothing here yet. Add the first thing your agent should know.
            </td>
          </tr>
        {/if}
        {#each knowledge.data as file (file.name)}
          <tr class="memory-row">
            <td>
              <button
                type="button"
                class="memory-row__open"
                disabled={frozen}
                onclick={() => openEdit(file)}
              >
                <span class="memory-panel__sr-only">Edit </span>
                <span class="memory-row__name">{displayName(file.name)}</span>
              </button>
            </td>
            <td><span class="memory-row__preview">{firstLine(file.content)}</span></td>
            <td class="panel__cell--right">
              <button
                type="button"
                class="btn btn--quiet btn--danger"
                disabled={frozen}
                aria-label={`Remove ${displayName(file.name)}`}
                onclick={() => openDelete(file)}
              >
                Remove
              </button>
            </td>
          </tr>
        {/each}
      </tbody>
    </table>
  {/if}

  {#if deliverySha !== null}
    <div
      class="memory-panel__delivery memory-panel__delivery--{deliveryView.tone}"
      role="status"
      aria-live="polite"
    >
      {#if deliveryView.tone === "pending"}
        <span class="memory-panel__delivery-dot pulse" aria-hidden="true"></span>
      {/if}
      <span>{deliveryView.text}</span>
    </div>
  {:else if instantNotice}
    <div class="memory-panel__delivery memory-panel__delivery--ok" role="status" aria-live="polite">
      <span>Changes are in place</span>
    </div>
  {/if}
</section>

<Modal open={target !== null} title={modalTitle} onclose={closeModal}>
  {#if target}
    {@const t = target}
    {#if t.kind === "delete"}
      <p class="memory-modal__confirm-text">
        This removes it from what {agentName} knows. Remove?
      </p>
      {#if modalError}
        <p class="memory-modal__error" role="alert">{modalError}</p>
      {/if}
      <div class="memory-modal__actions">
        <button type="button" class="memory-modal__cancel" disabled={frozen} onclick={closeModal}>Cancel</button>
        <button
          type="button"
          class="memory-modal__danger"
          disabled={frozen || deleteMutation.isPending}
          onclick={handleDelete}
        >
          {deleteMutation.isPending ? "Removing…" : "Remove"}
        </button>
      </div>
    {:else if reviewing}
      {#if diffTooLarge}
        <p class="memory-modal__diff-notice">
          Too much changed to preview line by line. Review your text, then save.
        </p>
      {:else}
        <div class="memory-modal__diff">
          {#each diffLines as line, i (i)}
            <p class="memory-diff-line memory-diff-line--{line.kind}">{diffMarker(
                line.kind,
              )}{line.text}</p>
          {/each}
        </div>
      {/if}
      {#if modalError}
        <p class="memory-modal__error" role="alert">{modalError}</p>
      {/if}
      <div class="memory-modal__actions">
        <button type="button" class="memory-modal__cancel" disabled={frozen} onclick={backToEditing}>
          Back to editing
        </button>
        <button
          type="button"
          class="memory-modal__primary"
          disabled={frozen || saveMutation.isPending}
          onclick={handleSave}
        >
          {saveMutation.isPending ? "Saving…" : "Save"}
        </button>
      </div>
    {:else}
      <form
        class="memory-form"
        onsubmit={(event) => {
          event.preventDefault();
          if (canReview) {
            reviewing = true;
          }
        }}
      >
        {#if t.kind === "add"}
          <div class="memory-form__field">
            <label class="memory-form__label" for="memory-filename">Name</label>
            <input
              id="memory-filename"
              class="memory-form__input"
              type="text"
              bind:value={filename}
              autocomplete="off"
              spellcheck="false"
              aria-describedby="memory-filename-status"
              aria-invalid={filenameError !== null}
              disabled={frozen}
            />
            <p class="memory-form__help">
              Lowercase letters, numbers, and hyphens. 1-40 characters.
            </p>
            <div id="memory-filename-status">
              {#if filenameError}
                <p class="memory-form__status memory-form__status--error" role="alert">
                  {filenameError}
                </p>
              {/if}
            </div>
          </div>
        {:else}
          <p class="memory-form__filename">{displayName(t.file.name)}</p>
        {/if}

        <div class="memory-form__field">
          <label class="memory-form__label" for="memory-content">What it knows</label>
          <textarea
            id="memory-content"
            class="memory-form__textarea"
            bind:value={content}
            rows="10"
            disabled={frozen}
          ></textarea>
          {#if content.trim().length === 0}
            <p class="memory-form__help">Add a bit of text before saving.</p>
          {/if}
        </div>

        <div class="memory-modal__actions">
          <button type="button" class="memory-modal__cancel" disabled={frozen} onclick={closeModal}>Cancel</button>
          <button type="submit" class="memory-modal__primary" disabled={frozen || !canReview}>
            {contentUnchanged ? "No changes yet" : "Review changes"}
          </button>
        </div>
      </form>
    {/if}
  {/if}
</Modal>

<Modal
  open={removeTarget !== null}
  title={removeTarget ? `Remove ${removeTarget.name}` : undefined}
  onclose={closeRemove}
>
  {#if removeTarget}
    <p class="intake-modal__confirm-text">
      The file will be removed. Everything the agent learned from it stays.
    </p>
    {#if removeError}
      <p class="intake-modal__error" role="alert">{removeError}</p>
    {/if}
    <div class="intake-modal__actions">
      <button type="button" class="intake-modal__cancel" disabled={frozen} onclick={closeRemove}>Cancel</button>
      <button
        type="button"
        class="intake-modal__danger"
        disabled={frozen || intakeDeleteMutation.isPending}
        onclick={handleRemove}
      >
        {intakeDeleteMutation.isPending ? "Removing…" : "Remove"}
      </button>
    </div>
  {/if}
</Modal>

<style>
  /* Memory in conversation (issue #615): one row, the state and what it
     means on the left, the switch on the right. Descriptions read in ink. */
  .memory-switch {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: var(--space-md);
    padding: var(--space-sm) var(--space-md);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--panel);
  }

  .memory-switch__text {
    display: flex;
    min-width: 0;
    flex-direction: column;
    gap: 0.1rem;
  }

  .memory-switch__label {
    color: var(--ink);
    font-size: 0.9rem;
    font-weight: 500;
  }

  .memory-switch__help {
    color: var(--ink);
    font-size: 0.9rem;
  }

  .memory-panel__sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip: rect(0, 0, 0, 0);
    white-space: nowrap;
  }

  .memory-panel__col-name {
    width: 14rem;
  }

  .memory-panel__col-action {
    width: 8rem;
  }

  /* The name cell is the way in to editing: a plain word that underlines
     on hover, not a button-looking button in every row. */
  .memory-row__open {
    display: block;
    max-width: 100%;
    overflow: hidden;
    padding: 0;
    border: none;
    background: none;
    color: inherit;
    font: inherit;
    text-align: left;
    text-overflow: ellipsis;
    white-space: nowrap;
    cursor: pointer;
  }

  .memory-row__open:hover:not(:disabled) .memory-row__name {
    color: var(--accent);
    text-decoration: underline;
  }

  .memory-row__open:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 1px;
  }

  .memory-row__open:disabled {
    cursor: not-allowed;
  }

  .memory-row__name {
    color: var(--ink);
    font-family: var(--font-mono);
    font-size: 0.8rem;
  }

  .memory-row__preview {
    display: block;
    overflow: hidden;
    max-width: 100%;
    color: var(--muted);
    font-size: 0.8rem;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .memory-panel__delivery {
    display: inline-flex;
    align-self: flex-start;
    align-items: center;
    gap: var(--space-xs);
    padding: var(--space-2xs) var(--space-sm);
    border: 1px solid var(--border);
    border-radius: var(--radius-pill);
    color: var(--muted);
    font-size: 0.85rem;
  }

  .memory-panel__delivery--ok {
    border-color: var(--ok);
    color: var(--ok);
  }

  .memory-panel__delivery--fail {
    border-color: var(--fail);
    color: var(--fail);
  }

  .memory-panel__delivery-dot {
    width: 0.5rem;
    height: 0.5rem;
    border-radius: 50%;
    background: var(--pulse);
  }

  .memory-form {
    display: flex;
    flex-direction: column;
    gap: var(--space-lg);
  }

  .memory-form__field {
    display: flex;
    flex-direction: column;
    gap: var(--space-2xs);
  }

  .memory-form__label {
    color: var(--ink);
    font-weight: 600;
    font-size: 0.9rem;
  }

  .memory-form__filename {
    margin: 0;
    color: var(--ink);
    font-family: var(--font-mono);
    font-weight: 600;
    font-size: 0.95rem;
  }

  .memory-form__input,
  .memory-form__textarea {
    padding: var(--space-xs) var(--space-sm);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--panel);
    color: var(--ink);
    font: inherit;
  }

  .memory-form__textarea {
    font-size: 0.85rem;
    resize: vertical;
  }

  .memory-form__input:focus-visible,
  .memory-form__textarea:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 1px;
  }

  .memory-form__help {
    margin: 0;
    color: var(--muted);
    font-size: 0.8rem;
  }

  .memory-form__status {
    margin: 0;
    font-size: 0.8rem;
  }

  .memory-form__status--error {
    color: var(--fail);
  }

  .memory-modal__confirm-text {
    margin: 0;
    color: var(--ink);
  }

  .memory-modal__diff {
    display: flex;
    flex-direction: column;
    max-height: 24rem;
    overflow-y: auto;
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
  }

  .memory-diff-line {
    margin: 0;
    padding: 0.1rem var(--space-xs);
    overflow-wrap: anywhere;
    font-family: var(--font-mono);
    font-size: 0.85rem;
    white-space: pre-wrap;
  }

  .memory-diff-line--added {
    background: color-mix(in srgb, var(--ok) 12%, transparent);
    color: var(--ok);
  }

  .memory-diff-line--removed {
    background: color-mix(in srgb, var(--fail) 12%, transparent);
    color: var(--fail);
  }

  .memory-diff-line--same {
    color: var(--muted);
  }

  .memory-modal__diff-notice {
    margin: 0;
    padding: var(--space-sm);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--bg);
    color: var(--muted);
    font-size: 0.85rem;
  }

  .memory-modal__error {
    margin: 0;
    color: var(--fail);
    font-size: 0.85rem;
  }

  .memory-modal__actions {
    display: flex;
    justify-content: flex-end;
    gap: var(--space-sm);
  }

  .memory-modal__cancel {
    padding: var(--space-xs) var(--space-md);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--panel);
    color: var(--ink);
    cursor: pointer;
  }

  .memory-modal__cancel:hover:not(:disabled) {
    border-color: var(--accent);
    color: var(--accent);
  }

  .memory-modal__cancel:disabled {
    opacity: 0.6;
    cursor: not-allowed;
  }

  .memory-modal__primary {
    padding: var(--space-xs) var(--space-md);
    border: none;
    border-radius: var(--radius-sm);
    background: var(--accent);
    color: var(--accent-ink);
    font-weight: 600;
    cursor: pointer;
  }

  .memory-modal__primary:hover:not(:disabled) {
    filter: brightness(1.05);
  }

  .memory-modal__primary:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }

  .memory-modal__danger {
    padding: var(--space-xs) var(--space-md);
    border: none;
    border-radius: var(--radius-sm);
    background: var(--fail);
    color: var(--accent-ink);
    font-weight: 600;
    cursor: pointer;
  }

  .memory-modal__danger:hover:not(:disabled) {
    filter: brightness(1.05);
  }

  .memory-modal__danger:disabled {
    opacity: 0.6;
    cursor: not-allowed;
  }

  /* The drawer the "Teach from a file" button opens: the upload form and
     the files already uploaded, stacked. No border of its own -- it lives
     inside the panel, and a box inside a box was the old shape's worst
     habit. */
  .intake-panel {
    gap: var(--space-md);
    width: 100%;
  }

  .intake-form {
    display: flex;
    flex-direction: column;
    gap: var(--space-md);
    padding: var(--space-md);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--bg);
  }

  .intake-form__field {
    display: flex;
    flex-direction: column;
    gap: var(--space-2xs);
  }

  .intake-form__label {
    color: var(--ink);
    font-weight: 600;
    font-size: 0.9rem;
  }

  .intake-form__input,
  .intake-form__textarea {
    padding: var(--space-xs) var(--space-sm);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--panel);
    color: var(--ink);
    font: inherit;
  }

  .intake-form__textarea {
    font-size: 0.85rem;
    resize: vertical;
  }

  .intake-form__input:focus-visible,
  .intake-form__textarea:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 1px;
  }

  .intake-form__help {
    margin: 0;
    color: var(--muted);
    font-size: 0.8rem;
  }

  .intake-form__status {
    margin: 0;
    font-size: 0.8rem;
  }

  .intake-form__status--error {
    color: var(--fail);
  }

  .intake-form__file-row {
    display: flex;
    flex-direction: column;
    gap: var(--space-2xs);
  }

  .intake-form__file-input {
    padding: var(--space-2xs) var(--space-sm);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--panel);
    color: var(--ink);
    font-weight: 600;
    cursor: pointer;
    font-size: 0.9rem;
  }

  .intake-form__file-input:hover {
    border-color: var(--accent);
    color: var(--accent);
  }

  .intake-panel__list {
    display: flex;
    flex-direction: column;
    gap: var(--space-2xs);
    margin: 0;
    padding: 0;
    list-style: none;
  }

  /* Condensed to a single line (roughly a third of the old stacked
     card's height) -- the memory-shelf ruling: this list grows on every
     chat teach, so each row needs to earn its space. */
  .intake-row {
    display: flex;
    align-items: center;
    gap: var(--space-sm);
    padding: var(--space-2xs) var(--space-sm);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--bg);
  }

  .intake-row__name {
    display: flex;
    flex: 1;
    min-width: 0;
    color: var(--ink);
    font-family: var(--font-mono);
    font-size: 0.85rem;
    font-weight: 600;
  }

  /* Paired with `-tail` below for a middle-truncation effect: this half
     shrinks and ellipsizes first, so a long name loses its middle rather
     than its (fixed, always-visible) tail/extension. */
  .intake-row__name-head {
    overflow: hidden;
    flex-shrink: 1;
    min-width: 0;
    white-space: nowrap;
    text-overflow: ellipsis;
  }

  .intake-row__name-tail {
    flex-shrink: 0;
    white-space: nowrap;
  }

  .intake-row__meta {
    flex-shrink: 0;
    color: var(--muted);
    font-size: 0.75rem;
  }

  .intake-row__status {
    display: inline-flex;
    flex-shrink: 0;
    padding: 0.15rem var(--space-xs);
    border: 1px solid var(--border);
    border-radius: var(--radius-pill);
    font-size: 0.75rem;
    font-weight: 600;
    white-space: nowrap;
  }

  .intake-row__status--pending {
    border-color: var(--warn);
    color: var(--warn);
    background: color-mix(in srgb, var(--warn) 12%, transparent);
  }

  .intake-row__status--ingested {
    border-color: var(--ok);
    color: var(--ok);
    background: color-mix(in srgb, var(--ok) 12%, transparent);
  }

  .intake-row__remove {
    flex-shrink: 0;
    padding: var(--space-2xs) var(--space-sm);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--panel);
    color: var(--muted);
    cursor: pointer;
    white-space: nowrap;
  }

  .intake-row__remove:hover:not(:disabled) {
    border-color: var(--fail);
    color: var(--fail);
  }

  .intake-row__remove:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }

  .intake-group {
    display: flex;
    flex-direction: column;
    gap: var(--space-2xs);
  }

  .intake-group__toggle {
    display: flex;
    align-items: center;
    gap: var(--space-xs);
    padding: var(--space-2xs) var(--space-sm);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--panel);
    color: var(--muted);
    font-size: 0.85rem;
    font-weight: 600;
    cursor: pointer;
  }

  .intake-group__toggle:hover {
    border-color: var(--accent);
    color: var(--accent);
  }

  .intake-group__chevron {
    display: inline-block;
    color: var(--muted);
    transition: transform 0.15s ease;
  }

  .intake-group__chevron--open {
    transform: rotate(90deg);
  }

  .intake-panel__note {
    margin: 0;
    color: var(--muted);
    font-size: 0.85rem;
  }

  .intake-modal__confirm-text {
    margin: 0;
    color: var(--ink);
  }

  .intake-modal__error {
    margin: 0;
    color: var(--fail);
    font-size: 0.85rem;
  }

  .intake-modal__actions {
    display: flex;
    justify-content: flex-end;
    gap: var(--space-sm);
  }

  .intake-modal__cancel {
    padding: var(--space-xs) var(--space-md);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    background: var(--panel);
    color: var(--ink);
    cursor: pointer;
  }

  .intake-modal__cancel:hover:not(:disabled) {
    border-color: var(--accent);
    color: var(--accent);
  }

  .intake-modal__cancel:disabled {
    opacity: 0.6;
    cursor: not-allowed;
  }

  .intake-modal__danger {
    padding: var(--space-xs) var(--space-md);
    border: none;
    border-radius: var(--radius-sm);
    background: var(--fail);
    color: var(--accent-ink);
    font-weight: 600;
    cursor: pointer;
  }

  .intake-modal__danger:hover:not(:disabled) {
    filter: brightness(1.05);
  }

  .intake-modal__danger:disabled {
    opacity: 0.6;
    cursor: not-allowed;
  }
</style>
