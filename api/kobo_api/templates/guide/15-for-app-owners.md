# Connect your own MCP server
<!-- summary: For a team whose app sits behind an MCP server: the steps, the token request and a worked example, so every agent gets a short token of its own. -->

This section is for a team that owns an app with an MCP server in front of it, when a room wants its agents to use that server. The room is connected to your app once, by one of its admins. From then on, each time an agent needs your server, the room's permission service asks your app for a token made for that one agent, for only what that agent was granted, and good for 15 minutes at most. You never make a key for each agent by hand, nothing of yours is stored in the room, and your own log names the agent behind every call.

Every app that issues its own tokens is connected this one way, so build to this page as written, and the room's admin has nothing to work out for your app alone.

## The steps, in order

1. **You build two addresses.** Your MCP server, and a token address that answers the request on this page. Both are HTTPS, and both answer the room directly: an address that sends a caller to a browser sign-in first will not work.
2. **You tell a room admin four things.** The server address, the token address, the email of the person who owns the app, and whether agents will only read or will also change things.
3. **The admin sends you four values, before anything is connected.** The issuer, the subject, the audience and the server a token is for. The admin reads them off the connection form, under Admin, Integrations, **MCP server**.
4. **You write the trust rule** from those four values, and tell the admin it is in place.
5. **The admin presses Connect.** There and then the room asks your token address for one token for itself, to check the rule. If your app refuses, the admin sees your app's own words and nothing is connected.
6. **Each agent is granted access by itself.** Its owner asks on the agent's page, under **What this agent can reach**, for reading or for reading and writing, and one of the room's reviewers approves. Only then does the room ask your app for a token in that agent's name.

The values come before the connection, not after. A rule written after the admin presses Connect means a first try that fails.

## What your app offers

- **A token address.** An HTTPS address that takes the request below and answers with a token.
- **One trust rule for the room.** Written once. It says which caller may ask for tokens. The room's admin gives you four values from the connection form: the issuer, the subject, the audience and the server a token is for.
- **Tokens that end by themselves.** 15 minutes or less. The room refuses a token that lasts longer, and one that does not say when it ends.
- **Tokens for one server.** A token works at the MCP server it was asked for and nowhere else.
- **Two scopes.** `read`, and `read write`. The room asks for what the agent was granted. Your server is what holds a token to it: the room does not sort your tools into the ones that read and the ones that change things.
- **Your own log.** Put the agent's name in the token as its subject, and record it with each call your server takes.

## The trust rule

The room proves who it is with a signed identity token, not a secret. Accept a request only when all of these hold:

1. The identity token is signed by the issuer the admin gave you. Check the signature against the keys the issuer publishes.
2. Its subject is the subject the admin gave you.
3. Its audience is the audience the admin gave you. That is your token address, exactly as the admin typed it, unless the form showed another.
4. It has not expired.

## The token request

The room sends a `POST` to your token address, form encoded, with these fields:

- `grant_type` is `client_credentials`.
- `client_assertion_type` is `urn:ietf:params:oauth:client-assertion-type:jwt-bearer`.
- `client_assertion` is the room's signed identity token.
- `agent` is the agent's name. It is absent when the room asks for itself: once when the admin connects your app, to check the rule, and when the tool gateway lists your server's tools. Record those as the room.
- `scope` is `read`, or `read write`.
- `resource` is your MCP server's address, the one the form shows as **Tokens are for**.

Answer `200` with JSON holding `access_token` and `expires_in`, the token's life in seconds, 900 at most. Make the token's subject the agent, its audience the `resource`, and its scopes the ones asked for and no more. Refuse a request with no scope, a scope you do not offer, or a `resource` you do not serve.

To refuse, answer with an error status and JSON holding `error` and `error_description`. The admin sees your words on the connection form, so say which of the issuer, the subject or the audience did not match.

There is no `client_id` in this request. The signed identity token is the whole proof of who is asking, so an app that insists on a `client_id` beside it refuses every room.

## A worked example

Every value here is made up. Yours come from the room's admin and from your own app.

The app's two addresses:

- MCP server: `https://tools.example.com/mcp`
- Token address: `https://tools.example.com/oauth/token`

The four values the admin sends, which become the trust rule:

- Issuer: `https://accounts.example.com`
- Subject: `1234567890`
- Audience: `https://tools.example.com/oauth/token`
- Tokens are for: `https://tools.example.com/mcp`

The room asks for a token for an agent named `scout` that was granted reading and writing. It sends a `POST` to the token address with the content type `application/x-www-form-urlencoded` and these fields:

- `grant_type`: `client_credentials`
- `client_assertion_type`: `urn:ietf:params:oauth:client-assertion-type:jwt-bearer`
- `client_assertion`: the room's signed identity token. Read its issuer, subject and audience and hold them against the rule.
- `agent`: `scout`
- `scope`: `read write`
- `resource`: `https://tools.example.com/mcp`

The app answers `200` with JSON holding two things:

- `access_token`: a token whose subject is `scout`, whose audience is `https://tools.example.com/mcp` and whose scopes are `read write`
- `expires_in`: `900`

The agent's calls then reach `https://tools.example.com/mcp` with the header `Authorization: Bearer` and that token. When the token runs out, the agent's next call brings a new request and a new token.

When the admin presses Connect, and when the tool gateway lists the server's tools, the same request arrives with no `agent` and with `scope` set to `read`. Answer it the same way, with the room as the token's subject.

A refusal, for a subject that does not match, is an error status such as `401` with JSON holding:

- `error`: `invalid_client`
- `error_description`: `the subject is not the one this app trusts`

## Before you ask to be connected

Check each of these yourself first. They are what goes wrong most often.

- Both addresses answer over HTTPS from outside your own network, with no browser sign-in in front of them.
- The token address takes a form encoded `POST`, and does not ask for a `client_id` beside the signed identity token.
- A request with no `agent` gets a token. It is the room asking for itself.
- `scope` is read as words with a space between them, so `read write` is two scopes.
- The answer holds `expires_in`, and it is 900 or less.
- A token made for another server's address is refused at your server.
- A `read` token can list every tool and cannot call one that changes something.
- Your log shows the token's subject beside each call.

## At your MCP server

- Take a token only when you issued it, it has not ended, and its audience is this server.
- Let a `read` token use only what reads.
- Record the token's subject, the agent, with every call. The room keeps its own record of which agent asked, what it was granted and who approved it.

## If your app cannot check a signed identity

Some rooms have no signed identity to show, and some apps cannot check one. Then the room signs in with a client id and secret: you make a pair for the room, the admin pastes it into the connection form, and the room's permission service keeps the secret. The request is the same, with `client_id` and `client_secret` in place of `client_assertion_type` and `client_assertion`. Everything else holds: one agent for each token, 15 minutes at most, one server. A secret is kept in this case, so change it as often as you change any other, and have the admin press **Replace** with the new one.

## When something changes

- **An agent's access is changed or taken away.** The next token is asked for with the new scope, or not asked for at all. The last token ends within its 15 minutes. There is nothing to delete at your end.
- **Your token address or server address changes.** Tell the room's admin, who presses **Replace** on the connection.
- **The connection is removed.** The room stops asking. Take the trust rule away when you like.

The room's side of this, what its admin sees and picks, is under Integrations. See "Access and groups".
