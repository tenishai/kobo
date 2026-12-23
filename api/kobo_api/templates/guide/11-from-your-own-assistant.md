# From your own assistant
<!-- summary: The room is an MCP server. Connect your assistant and create, wire and manage agents from a conversation. -->

Everything on these pages can also be done from your own assistant, because the room is an MCP server. Once connected, your assistant can read this guide, create an agent, set its secrets, ask for what it may reach, give it a Slack app, teach it, and restart it, all from a conversation, as you.

## Connect

Add the room to your assistant as a remote MCP server. The address is this room's address followed by `/mcp`:

```
https://kobo.example.com/mcp
```

This is an example address. A room that serves assistants shows its own here.

In Claude Code that is one command: `claude mcp add --transport http kobo` followed by the address. In any other assistant, add a remote MCP server with this address.

What happens next depends on how this room knows who you are. The **Connect your assistant** card at the top of this page says which of the three applies here.

- **The room has no sign-in and runs on your own computer.** There is nothing to sign in to. Your assistant connects at once and acts as the person the room belongs to. The room answers an assistant only on the computer it runs on, so the address starts with `http://localhost`.
- **You sign in to the room.** Your assistant opens a page of this room in your browser. Sign in if the room asks, check who is asking to connect, and press **Allow**. Press **Cancel** and nothing is connected.
- **Your organisation's sign-in.** Your assistant sends you to the sign-in your organisation set up for assistants. When you are through it, your assistant is connected.

In every case your assistant acts as you, with your permissions and nothing more. There is no shared service account. Where people sign in, the room keeps checking that you are still with the organisation for as long as your assistant stays connected, so a person who has left is signed out within the hour.

The first thing to try is the whoami tool. It tells you who the room thinks you are, whether you operate the room, and which groups you belong to.

## Read the guide first

The guide tool returns this guide, section by section. "What kobo is" is the overview to start from when someone asks what the room is or which options it has. Ask your assistant to read the relevant section before it acts, so it knows what a step does and what the room will ask for.

## A short list of tools, and the rest by name

Your assistant is given a short list of tools, the ones it needs first or all the time: the guide, whoami, list agents, get agent, list personas, create agent, chat, teach, feed, get agent access and request access. Everything else the room can do is an operation, which your assistant finds and then runs by name with four more tools:

- **operations**: what the room can do, area by area, one line each. Asked about one area or one operation, it says what the operation takes, who may run it and which tool runs it.
- **read**: runs an operation that only reads.
- **change**: runs an operation that changes something.
- **change destructive**: runs an operation that destroys something or cannot be undone, such as removing a secret, restarting an agent or deciding a learning. Expect your assistant to tell you what will happen and ask first.

You do not name tools yourself. Ask for what you want, and your assistant finds the operation and runs it. A call through the wrong one of the three is refused in a sentence that names the right one, and nothing happens.

If your assistant keeps a list of tools it may use without asking you, that list is by tool: allowing **read** allows every operation that only reads, and allowing **change** or **change destructive** allows every operation of that kind.

## What it can do

Look around:
- **whoami**, **list agents**, **get agent**: who you are and what you can see, with what the dashboard's cards show for each agent. An agent's page carries its persona, model, skills, checklist, whether it is up, what it runs on and its Slack state. For a connected agent it also carries the three lines its page shows about where it stands (`checks`): deployed, set up for the tools, taking messages from Slack.
- **list personas**, **list skills**, **list tools**, **list models**: the catalogs the create form draws from. **list skills** is your organization's own catalog, the Company skills an agent's Skills section picks from; a skill the room copied from its publisher's own repository names that publisher, and a skill named for a vendor says which.
- **list vendor skills**, **get vendor skill**: the Vendor skills an agent's Skills section picks from, which are the skills of the vendors a room admin offers. The list can be several hundred long, so ask for one vendor or for words in a skill's name or description; the answer says how many match and how many it left out. **get vendor skill** shows one skill's instructions and file names before you add it.
- **list agent skills**: what an agent carries, as its Skills section lists it, with when the room last checked that against the agent's files.
- **get agent access**: the Access tab. What the agent holds, what is waiting for a reviewer, what it can ask for, and its GitHub repositories.
- **get slack**: where the agent stands with Slack, and whether its app needs an update.
- **agent activity**: what the agent did outside the room this week, each tool call and each credential it borrowed.
- **feed**: an agent's colleague conversations.
- **list agent secrets**: secret names only, never values, plus plain variables.
- **list agent owners**, **list groups**: who an agent is shared with under **Owners**, and the room's groups with the ones you are in.
- **agent spend**, **get long task limit**: the Harness tab's **Model use** panel and **Auto compact** row.
- **list helper models**, **get helper model**: the models the room allows as helper models with the room's default, and the Harness tab's **Helper model** row for one agent, which says whether it uses the room's default or its own choice.
- **get build log**: the end of the latest build's log, as the **Build log** button shows it, with keys and tokens cut out. It answers the last 100 lines unless you ask for more.
- **list knowledge**, **list memory files**, **list agent tools**: what the agent knows from the start, the files it was given to learn from, and the tool files it carries. **list knowledge** names the files; ask for one by name to read its text.
- **list colleagues**, **list requestable agents**: the agents it may talk to now, and the ones in other groups it could ask for.
- **get persona**, **list archived personas**: one catalog persona in full, and the ones that were archived.

Create and shape an agent:
- **create agent**: persona, group, name, tags, skills, model. Same rules as the form, same checklist on the agent's page.
- **set agent persona**, **set agent skills**, **add agent tool**: change what the agent is and does. **get agent persona** reads the persona it runs, and **edit agent persona** rewrites that copy in place, as **Edit persona** does.
- **get guardrails**, **set guardrails**: the rules the agent follows on every task, each with where it came from. Set sends the whole list back with your change, so read it first; the agent follows the new list from its next task.
- **create persona**, **move persona**, **archive persona**: the persona builder and the Manage row from chat. **edit persona** rewrites a catalog persona, as **Edit** on the full persona does, and **unarchive persona** brings an archived one back.
- **save knowledge**, **delete knowledge**, **add memory file**, **remove memory file**: the files under **Harness, Memory**. Saving a knowledge file replaces one of the same name, so your assistant asks first.
- **remove agent tool**: take a tool file off the agent.
- **set long task limit**: give the agent its own share on the **Auto compact** row, or put it back on the room's.
- **set agent model**: move a running agent onto another model from the room's list. The agent restarts on it.
- **set helper model**: give the agent a helper model of its own for its small side tasks, or no helper, or put it back on the room's default. The agent restarts once.
- **set colleague mode**: `default`, `roster-only` or `none`, the **Asks other agents** choice under **Harness, Agent to agent**.
- **set agent memory**: the Harness tab's **Memory** switch, on or off. **get agent** shows where it stands.
- **set agent skills** adds every skill you name as one update and one restart of the agent, the way the page does, and says which it left out because the agent already has them. It also refreshes an attached catalog skill to the version the catalog serves now, in one commit. Give it a vendor skill as **list vendor skills** names it and it adds that too, in the same update, copied from its publisher's own repository at the version the room read.
- **create skill**, **create tool**: publish to your organization's catalogs.

Run it:
- **set agent secrets**, **set agent env**, **restart agent**: the Secrets tab from chat. Changes reach the agent on restart.
- **create slack app**: the room makes the agent a Slack app and answers with a link. You open the link and allow the app in Slack; that one step is yours.
- **update slack app**: when the room asks Slack for more than an installed app was allowed, this refreshes the app and answers with the link to approve what is new.
- **set slack wake**: mentions only, mentions then the thread, or every message in the channel. The same tool names the emoji whose reaction also wakes the agent, says whether its slash command is answered in public channels it has not been added to, and says what another app's mention may do.
- **set slack reading**: whether the agent may read the channels it has been invited to, beyond the conversation it was woken in.
- **wire slack**: the older way, for a room that does not make Slack apps. Paste the tokens for an app you created from the manifest.
- **chat**, **teach**: talk to the agent and file a note. When the agent stops to ask you a question, your assistant puts it to you and sends your answer back with the conversation so far, so the agent knows what it is an answer to.
- **list learnings**, **decide learning**, **decide learnings bulk**: the Learnings section from chat.
- **retry agent**: the **Retry** button, for an agent whose build failed or is waiting. **get agent** shows the checklist as it carries on.
- **add agent owner**, **remove agent owner**: the **Owners** list. Add a person with **Can see** or **Can manage**, or take their access back. Only the agent's owner or an operator changes the list.
- **request colleague**, **accept invite**: ask for an agent to work with one in another group. Where the room reviews access, the request waits for a reviewer in Admin, under Review. Otherwise the other agent's owner accepts it, and **get agent** lists the invites waiting on an agent you manage. **decline invite** turns one down, and **revoke invite** withdraws one you sent or ends one that was accepted.

Give it access:
- **set agent repositories**: which GitHub repositories the agent may work with. One taken out stops at once. One added to a set the agent already uses waits for a reviewer.
- **turn on read access**, **turn off read access**: **Full read** and **Off** under **Read-only access** on the Access tab, for one connection. On asks a reviewer for every read permission the connection allows, in one request. Off takes it all back at once.
- **request access**: ask for a permission by name on something the room is connected to. This is how an agent gets read access to one part of a vendor, such as one area of an AWS account, in place of all of it; the Access tab then shows that connection as **Part**. It is also how an agent gets a permission that full read does not include, such as using a project's models on Google Cloud: the Access tab lists none of those to tick. Nothing is granted by asking; a reviewer decides in Admin, under Review.
- **remove access**: give back a permission the agent holds. It needs no review, and the agent stops being given it at once.
- **list write options**, **get write option**, **list write scope values**, **check write request**, **request write access**: write access for exactly what it is for, one change at a time. On a cloud (AWS, Google Cloud, Azure), and on any connection a room admin set that way, this is the only way to ask. On a connection that lists its write permissions on the Access tab, your assistant can also request one of those whole with **request access**, and a change stays the narrower request. Say what the agent must change. Your assistant reads which changes the connection can be asked to allow and what narrows each one, lists the real things to choose from (the spreadsheets the agent can edit, the repositories in its set, a server's tools) so you pick and it never guesses, checks the request, reads back the one line a reviewer will see, and files it when you agree. It aims for the narrowest request that does the job. When you need something wider it asks you first and writes down why, and the reviewer sees it marked as wider than suggested. Some vendors also take a custom change, for something no described change covers: your assistant names exactly what it opens (on AWS the actions and the resources; on Google Cloud, Azure, Okta, Fastly and Google Workspace the service, the method, the path and the keys of the body), uses it only when nothing else fits, and tells you so. One request is one change. Before it files, it tells you when this room keeps part of a change closed, or cannot open it at all, and why. You can do this for an agent you own or manage, or as a room operator.
- **get write request**: where a write request stands: waiting, approved, approved for less than was asked, denied with the reviewer's reason, or withdrawn, which is a request taken back before anyone decided it.
- **withdraw write request**: take back a request that still waits, the same as **Take back** on the Access tab. It works for a write request, for a request for permissions and for the one a Read access switch filed. Nothing was granted, so nothing is revoked, and the request then reads withdrawn, never denied. To change a request that waits, take it back, then file the one you want. You can do this for a request you filed, for an agent you own or manage, or as a room operator.
- **request group**: ask a room admin to add a group the room does not list yet.

Operators only: **move agent** between groups. An agent's owner or an operator can **set runtime image**.

A new room's first model can be set up from a conversation too. **get setup** says whether the room still needs one. A room admin, or the person a room with no sign-in belongs to, then uses **find local models** or **find models** to see what an address serves, and **finish setup** to connect it and offer the models chosen. A key you give is kept by the room and is never read back.

An agent that runs its team's own code can be read, moved, given access and given a Slack app like any other. Its variables are an operator's to change here, and its persona and skills live in its own repository.

## What it will not do

Your assistant cannot allow a Slack app into your workspace or approve what an app may do there; Slack asks a person, so it hands you the link. It cannot approve an access request or a write request; a reviewer does that in the room, on the Review page. It cannot read a secret's value back. And it cannot destroy an agent; that stays a button on the page, for an operator, with the name typed by hand.

Every call is recorded with your identity, the same as a click in the room.
