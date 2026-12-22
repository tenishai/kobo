# Create your first agent
<!-- summary: New agent, pick a persona, type a name, choose a group. The room does the rest. -->

Press **New agent** in the left rail. The room asks how you want to start:

- **Build an agent.** Pick a persona and the room builds and deploys it. Start here.
- **Connect a repository you already have.** Your code, your runtime. Covered in "Before you start".

Choose **Build an agent**. The create form is one column with four fields.

## 1. Persona

A persona is who the agent is: its manner, its judgment, and the work it does. The list opens with the room's five **built-in** personas. Above it, a pill for each group that has personas of its own; press one to see them. The search box looks across every group by name and description.

Rest your pointer on a persona to see its card, and **Read the full persona** for all of it. If nothing fits, **Build your own persona** opens the persona builder without leaving the form. See "Personas".

## 2. Name

Type the agent's name. Lowercase letters, numbers and hyphens, 2 to 24 characters. The form checks availability as you type. A name is a name, so `release-notes` or `ledger` works; a hyphenated list of traits does not.

## 3. Group

Who can see and use this agent. The menu opens with **Your groups**, the ones you are in. Pick one of those.

The room's other groups follow, each listed once, so you can see what exists. They are greyed out: you create an agent in a group you are in. The groups you are in also show under your email in the bottom left corner of the room.

If your group is not listed, choose **My group is not listed**, type its name, and press **Request it**. An admin adds it, and you create the agent once it is there.

## 4. Model

The model the agent thinks with. Each row is a model by its name, the one the room gives it or the model's own. Pick the one the work calls for: a family's larger model for hard thinking, a smaller one for simple, quick work. You can change it later on the agent's Harness tab.

When the room reaches its models through the model gateway, the list is one list across every cloud the room is connected to, and a short tag after each name says where that model comes from: GCP, AWS, Azure or Self-hosted. A room admin chooses which models the list offers, under Admin, Models; a model nobody has chosen is not in it. A model in grey cannot be picked yet, and the grey words beside it say why: its cloud is not connected, or the model gateway is not answering. With no model available at all, **Create agent** stays off and one sentence asks for a cloud with models to be connected under Admin, Integrations, first.

**Helper model**, under the model, is a second, smaller model the agent uses for small side tasks such as deciding what to remember. The list is the models a room admin allows as helpers, and it starts on the one marked **Room default**. Leave it there and the agent follows the room: when an admin changes the default, the agent moves to the new one. Pick another model and that is the agent's own choice. **No helper. Its own model does these tasks.**, the last row, leaves those tasks on the agent's own model. The row is not shown when the room offers no helper models.

Press **Create agent**. The room takes you to the agent's page, where a checklist shows the build as it happens. Nothing else is asked of you.
