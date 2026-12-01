# tenish-kobo

The API behind [Kobo](https://github.com/tenishai/kobo), a room where a person on any team
builds an AI agent, deploys it with one click, and decides who and what it can reach.

This package is the FastAPI backend: the composer, the provisioner, access policy and
integrations, plus the MCP server a person's own assistant connects to. The web UI, the
container image and the deploy manifests live in the repository, not in this package.

```bash
pip install tenish-kobo
```

To run the room, start from the repository's README and
[docs/operating.md](https://github.com/tenishai/kobo/blob/main/docs/operating.md). The
changelog is [CHANGELOG.md](https://github.com/tenishai/kobo/blob/main/CHANGELOG.md).

MIT licensed. See [LICENSE](https://github.com/tenishai/kobo/blob/main/LICENSE).
