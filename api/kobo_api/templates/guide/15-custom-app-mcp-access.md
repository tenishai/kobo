# Custom app MCP access
<!-- summary: How a team gives this room's agents access to its own app through the app's MCP server: the values to trust, the token request and the steps. -->

This is how your team gives this room's agents access to an app you own, through the app's MCP server. A room admin connects your app once. After that, each time an agent needs your server, the room asks your app for a token made for that one agent, for only what it was granted, good for 15 minutes at most. You make no key for each agent by hand, nothing of yours is stored in the room, and your own log names the agent behind every call.

Every app is connected this one way, so build to this page as written.

## The values your app trusts

The room proves who it is with a signed identity token, not a secret. Your app keeps one rule that names the room:

```
Issuer: https://accounts.example.com
Subject: 1234567890
Audience: your token address, exactly as you give it to the admin
Tokens are for: your MCP server's address, exactly as you give it to the admin
```

These are example values. A room that has a signed identity shows its own here.

The room uses both of your addresses exactly as you give them. It adds nothing to them and takes nothing off, so give each one whole, path included. Your server's address can be any path your app serves it at, such as `https://tools.example.com/mcp` or `https://tools.example.com/mcp/reports`. That same address is the `resource` in every token request, so it is the audience your tokens carry.

Accept a token request only when the identity token in it is signed by that issuer, carries that subject and that audience, and has not expired. Check the signature against the keys the issuer publishes.

## What the room sends

A `POST` to your token address, form encoded. For an agent named `scout` that was granted reading and writing, the fields are:

```
grant_type=client_credentials
client_assertion_type=urn:ietf:params:oauth:client-assertion-type:jwt-bearer
client_assertion=(the room's signed identity token)
agent=scout
scope=read write
resource=https://tools.example.com/mcp
```

- There is no `client_id`. The identity token is the whole proof of who is asking.
- `scope` is `read`, or `read write`. The room sends those two words and no others. If your app has scope names of its own, map these to them at your token address.
- `agent` is missing when the room asks for itself: once when the admin connects your app, and when the tool gateway lists your tools. Those ask for `read`. Record them as the room.

## What your app answers

Answer `200` with JSON:

```
{"access_token": "(the token)", "expires_in": 900}
```

- The token's subject is the agent, its audience is the `resource`, and its scopes are the ones asked for and no more.
- `expires_in` is the token's life in seconds, 900 at most. The room refuses a longer one, and one that does not say when it ends.
- To refuse, answer an error status with JSON holding `error` and `error_description`. The room's admin sees your words, so say which value did not match.

## At your MCP server

- Take a token only when your app issued it, it has not ended, and its audience is this server.
- Let a `read` token use only what reads. The room does not sort your tools into the ones that read and the ones that change things. Your server does.
- Record the token's subject, the agent, with every call.

## The steps

1. **Build it.** The token address, and the trust rule from the values above. Both of your addresses are HTTPS and answer the room directly, with no browser sign-in in front of them.
2. **Tell a room admin** your server address, your token address, the email of the person who owns the app, whether agents only read or also change things, and which groups' agents should be offered it if not every group's.

   An app with more than one environment, or more than one server, is one connection for each. Each has its own server address and its own token address, and an agent asks for the ones it needs. Name each for what it reaches, such as Reports Dev and Reports Prod.
3. **The admin connects it** under Admin, Integrations, **MCP server**. The room asks your app for one token there and then. If your app refuses, the admin sees why and nothing is connected.
4. **Each agent asks for access** on its own page, under **What this agent can reach**, and one of the room's reviewers approves. Only then is a token asked for in that agent's name.

## If your app cannot check a signed identity

Make a client id and secret for the room instead. The admin pastes the pair into the connection form, and the request carries `client_id` and `client_secret` in place of the two `client_assertion` fields. Everything else is the same. A secret is kept in this case, so change it as often as you change any other, and have the admin press **Replace** with the new one.

## When something changes

- **An agent's access changes or ends.** The next token is asked for with the new scope, or not at all. The last one runs out within 15 minutes. There is nothing to delete at your end.
- **Your addresses change.** Tell the room's admin, who presses **Replace** on the connection.
- **The connection is removed.** The room stops asking. Take the trust rule away when you like.
