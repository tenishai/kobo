# For app owners
<!-- summary: For a team whose app sits behind an MCP server: what the app offers so a room connects it once and every agent gets a short token of its own. -->

This section is for a team that owns an app with an MCP server in front of it, when a room wants its agents to use that server. The room is connected to your app once, by one of its admins. From then on, each time an agent needs your server, the room's permission service asks your app for a token made for that one agent, for only what that agent was granted, and good for 15 minutes at most. You never make a key for each agent by hand, nothing of yours is stored in the room, and your own log names the agent behind every call.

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
