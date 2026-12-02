# linuxdo-mcp skills

Three skills, one per question shape. Load only the one you need.

| Skill | Answers |
| --- | --- |
| [linuxdo-mcp-engineering](linuxdo-mcp-engineering/SKILL.md) | Where code goes, what an MCP tool looks like, error contract, tests, gates |
| [linuxdo-transport](linuxdo-transport/SKILL.md) | How a request gets through Cloudflare, credentials, cookies, doctor |
| [discourse-forum-api](discourse-forum-api/SKILL.md) | Which endpoint and which JSON field, with verified payload shapes |

Order of use when building a new tool: endpoint and fields (`discourse-forum-api`)
→ transport conditions (`linuxdo-transport`) → layering, contract, and tests
(`linuxdo-mcp-engineering`).

Verified facts in these skills carry a date. When a probe contradicts one,
update the skill in the same change as the code.
