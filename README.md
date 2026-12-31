# evo-plugin-lark

An [evo-agents](https://github.com/maycuatroi1/evo-agents) plugin that connects a project to Lark Suite tasks, the
way [boring-cli](https://github.com/maycuatroi1/boring-cli) does. The project's agents get MCP tools and its members
get `evo-agents hub lark ...` commands for the same work:

| Tool / command | What it does |
| --- | --- |
| `lark__status`, `hub lark status` | how the project reaches Lark and whether the token works |
| `lark__tasklists`, `hub lark tasklists` | the tasklists, with their GUIDs |
| `lark__sections`, `hub lark sections [TASKLIST]` | the sections of a tasklist |
| `lark__tasks`, `hub lark tasks [SECTION] [--completed true/false]` | the tasks of a section |
| `lark__task`, `hub lark task TASK` | one task as Markdown, with its comments and attachments |
| `lark__comment`, `hub lark comment TASK TEXT` | comment on a task |
| `lark__move`, `hub lark move TASK [--section-guid ...] [--comment ...]` | move a task to a section, the solved one by default (`boring solve`) |
| `lark__create`, `hub lark create SUMMARY [--description ...] [--due YYYY-MM-DD]` | create a task |

## Set it up for a project

The plugin signs in one of two ways; an app wins when both are set.

**As a Lark app.** Make a custom app in the Lark Developer Console, give it the Task v2 scopes (read and write tasks,
tasklists, sections and comments, read attachments), publish it, and add the app to each tasklist it should see.

```sh
evo-agents hub plugin config lark --project P --set app_id=cli_xxx
evo-agents hub plugin config lark --project P --secret app_secret   # reads it from stdin
```

**As a boring-cli user.** Run `boring setup`, then hand the plugin the `jwt_token` of
`~/.boring-agents/config.yaml`. The plugin asks the Boring server (`boring_url`, by default
`https://boring.omelet.tech/api`) for that user's Lark token, as boring-cli does, and sees what the user sees.

```sh
evo-agents hub plugin config lark --project P --secret boring_token   # reads it from stdin
```

Then the defaults, the GUIDs `boring sections` or `hub lark sections` print:

```sh
evo-agents hub plugin config lark --project P --set tasklist_guid=... --set section_guid=... --set solved_section_guid=...
```

`domain=feishu` points the plugin at open.feishu.cn instead of open.larksuite.com. `write_role` (default `writer`)
is the lowest project role that may comment, create and move tasks from the CLI.

## Develop

```sh
python -m unittest discover -s tests -v
evo-agents plugin test .
```

Release: raise `version` in `evo-plugin.json`, then tag `vX.Y.Z` and push the tag. The CI signs the bundle with
Sigstore and makes the GitHub Release a hub installs with `evo-agents hub plugin install --github canhwindy/evo-plugin-lark`.
