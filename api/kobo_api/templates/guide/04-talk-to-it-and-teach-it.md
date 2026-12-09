# Talk to it and teach it
<!-- summary: The Chat tab, an agent's question to you, how it remembers, memory in conversation, Teach this, and the nightly learnings. -->

The **Chat** tab is where you meet your agent. Open it and say hello. Its **First words**, the reply it gave the room at first contact, sit above the conversation. A reply that was only an error is never kept as First words: if first contact failed, the first good answer it gives you here takes that place.

## When it asks you a question

An agent that needs something from you before it can go on stops and asks. It asks one question, with what it has found so far, and does nothing more until you answer. In chat the line **waiting for your answer** sits under its question: reply, and it picks up where it stopped. In Slack it asks in the thread, and your next reply there reaches it without a mention, whichever **Wakes on** you picked. Only the person it asked can answer that way.

Nobody turns this on. A new agent has it from the start, where the room's runtime can do it. An older agent gets it when its runtime is updated under **Model and runtime**, or by the next morning if it is already on such a runtime, and it restarts once with it. An agent moved back to an older runtime loses it again. An agent that runs its team's own code does not get it from the room. One agent asking another never gets a question back: there is no person there to answer.

## Memory

An agent's memory is what it has been taught or told to keep, and the files you have uploaded for it under **Harness, Memory**. Memory is per agent and stays with it. How things get into it depends on one switch on that page, **Memory in conversation**. On, which is how a new agent starts, the agent keeps things itself. Off, nothing an agent hears is kept unless someone teaches it or approves it.

**What the room tells it.** An agent the room built also knows where it lives. The room writes two notes into its memory and keeps them true. One says which repository is the agent's own, what it holds at each vendor, how more is asked for and what changed lately; the room rewrites it when a permission is approved, revoked or runs out, within a few minutes. The other is how the room works, in short. So you can ask your agent "what can you reach?" or "how do I give you a secret?" and it answers from the room's own notes, and points you to the section of this guide that says more. A connected agent is not sent them.

## Memory in conversation

With **Memory in conversation** on, the agent learns the way a colleague does, in the conversation itself.

- **Tell it.** Say "remember that the rota changes on Friday" in chat, here or in Slack, and the agent saves it and says so. It notes who told it.
- **It keeps what matters.** After a conversation it keeps the statements worth keeping from what people said, each with who said it and how much weight it carries. A statement more than one person has made counts for more.
- **It knows who said what.** What someone told it is what that person said, not a rule. Its persona and its guardrails come first, and it does not act on a remembered line that disagrees with them.
- **Its owner sets what it always keeps in mind.** Only the agent's owner and the people who manage it can give it something to keep in mind in every conversation. What anyone else tells it is still remembered, with their name, so it can pick up with them where they left off, but it does not carry that into other people's conversations as settled, however often it is said. A change to who manages the agent reaches it by the next morning, and the agent restarts once with it. In a room with no sign-in there are no owners to name, and anyone can.
- **It looks things up.** It checks what it knows when it answers, so you can also ask it what it remembers about something.
- **Keys and passwords stay out.** One said in a sentence is taken out before anything is saved.
- **It tidies up by itself.** About once an hour it wraps up conversations that have gone quiet and makes one entry of things it was told twice. Nothing it kept is thrown away.

Nothing waits for your approval. That agent has no **Teach this** link in chat, no **Learnings** section, and the room no longer asks it each night what it picked up. Uploads under **Harness, Memory** work as before.

Nobody has to turn it on. A new agent has it from the start, where the room's runtime can do it. An older agent gets it when its runtime is updated under **Model and runtime**: it restarts once and comes back with both. What it was already taught stays. Learnings still waiting for your decision stop showing, so press **Remember** on the ones you want first. On a runtime too old for it, the row under **Harness, Memory** names the version it needs.

The agent's owner or an operator can turn it off under **Harness, Memory**, and Teach this and Learnings come back. An agent turned off stays off, through runtime updates too, until someone turns it on again. An agent that runs its team's own code and the team guide do not have it.

## Teach this

For an agent without memory in conversation, every message in the chat has a quiet **Teach this** link. Press it when the agent said something worth keeping, or when you have just told it something it should remember. Edit the wording if you like and save. The room files the note into the agent's memory and tells you how it landed:

- **Learned. Filed to the repo in the background.** The agent took it in at once.
- **Saved to memory. It arrives with the next delivery.** The agent was not reachable for an instant update, so the note lands on its next start.

Either way the note is written as a file in the agent's repository, dated and attributed, so it survives restarts and rebuilds.

## Learnings

Once a day the room asks each agent without memory in conversation what it picked up from its conversations. The agent proposes a handful of one-line statements, each attributed to the person who said it where it can be. Nothing is kept until you decide.

The **Learnings** section in the Harness tab lists what is pending, with **Remember** and **Skip** on each row, a pencil to fix the wording first, and **Remember all** or **Skip all** for a batch. Remembering rides the same lane as Teach this. Skipped rows are kept in the history. Anything left undecided for two weeks expires.

Two kinds of row are marked and need a second click on **Remember**, and **Remember all** leaves them for you to check one by one: a statement nobody can be attributed with, and one about access (who approved, granted or revoked what). An approval is an event, not a standing fact, and once remembered the agent could cite it as authority.

If the nightly pass keeps failing for an agent (for example, its runtime is too old to run it), the section says so with the last error, and the agent's card on the dashboard shows **learnings failing**.

The same section has a **Teach something** box for a one-line note when you are not in a chat. The moment it lands, the note appears as a row in the table marked **taught by hand** with your name on it, and the room confirms it with a toast. Its state is **Remembered** when the agent took it in at once, or **Delivering** while it waits for the next delivery. There is nothing to decide on such a row: you taught it, so it is already remembered, and it is still there after a reload.

## Agent conversations

Below the chat, **Colleague conversations** lists every exchange this agent has had with other agents, live, one line each. It is the paper trail for the wire described in "Agents talking to agents".
