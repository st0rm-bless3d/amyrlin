# Amyrlin

Works through your GitHub issues with a coding agent while you sleep, and leaves pull requests to review in the morning.

- You put a label on an issue. Amyrlin picks it up, one at a time, in the hours you allow
- Works with any coding agent that runs from the command line
- The agent runs in a sandbox. It never sees your GitHub login, and it reaches only the hosts you list
- Runs the new tests without the change and with it, so you can see that they test something
- Can ask a second agent to review what the tests do not show
- Merges by itself only if you turn that on, and only when your checks pass
- Stops after two failed attempts, remembers what went wrong, and asks you when a person has to decide
- Sends one report in the morning

## Install

You need Linux with systemd, Python 3.11, [bubblewrap](https://github.com/containers/bubblewrap), Git, `pipx` and the
[GitHub command line](https://cli.github.com), signed in with `gh auth login`.

```sh
git clone https://github.com/st0rm-bless3d/amyrlin
pipx install ./amyrlin
cp amyrlin/amyrlin.toml ~/.config/amyrlin.toml
```

Change `~/.config/amyrlin.toml` for your repository and your agent:

```toml
repo = "you/project"
hours = "22:00-07:00"
mounts = ["~/tools/my-agent"]          # where the agent is installed

[worker]
command = ["my-agent", "--no-questions"]
hosts = ["api.example.com"]            # what the agent has to reach
```

The agent gets its instructions on standard input, or in place of `{prompt}` if the command contains that. Turn off its
own questions and its own sandbox. Then sign it in, in a home folder that only Amyrlin uses:

```sh
mkdir -p ~/.local/state/amyrlin/worker
HOME=~/.local/state/amyrlin/worker my-agent login
amyrlin check
```

`check` tries every part once, creates the labels and tells you what is missing. Label an issue with `amyrlin` and
watch the first run:

```sh
amyrlin run --once
```

Then let it start by itself:

```sh
mkdir -p ~/.config/systemd/user
cp amyrlin/systemd/* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now amyrlin.timer
loginctl enable-linger
```

For the morning report, set `notify` and enable `amyrlin-report.timer` too.

## Labels

| Label | |
|---|---|
| `amyrlin` | You add it: work on this issue |
| `claimed` | Amyrlin works on it now |
| `needs-owner` | It waits for you. The last comment says why. Answer there and remove the label to hand it back |
| `stalled` | It gave up. Add a hint and remove the label to let it try again |

`amyrlin pause` starts no new issue, `amyrlin resume` goes on, and `amyrlin report` shows the last 24 hours. To cancel
a run, take the `amyrlin` label off.

## Settings

| Setting | Default | |
|---|---|---|
| `repo` | | `owner/name` |
| `owners` | the owner of `repo` | Only issues and comments of these accounts count |
| `label` | `amyrlin` | The label that hands over an issue |
| `first` | `[]` | Issues with one of these labels go first |
| `hours` | always | When a new issue may start, such as `22:00-07:00` |
| `runs` | `20` | Runs in a day |
| `attempts` | `2` | Attempts at one issue |
| `minutes` | `180` | The longest run |
| `silence` | `15` | Minutes without any sign of life until a run is stopped |
| `merge` | `false` | Merge when the checks pass and the tests or the reviewer show that the change works |
| `checks` | `[]` | What must pass on GitHub, as `Workflow / job` |
| `method` | `squash` | `squash`, `merge` or `rebase` |
| `after_merge` | | A command on your machine after a merge, such as a deployment. `{commit}` is the merged commit |
| `protected` | `[]` | More paths that only a person may change, such as `deploy/` or `*.tf` |
| `mounts` | `[]` | Folders that the sandbox may read, such as the agent and its runtime |
| `share` | `[]` | Ignored folders that the tests need, such as `node_modules` |
| `tests` | Python, shell, Node | A command for each file extension: `".rb" = ["ruby", "{path}"]` |
| `notify` | | A command that reads the report, such as `["curl", "-sfT", "-", "https://ntfy.sh/my-topic"]` |
| `state` | `~/.local/state/amyrlin` | Clones, logs and the homes of the agents |

`[worker]` and `[review]` take the same settings:

| Setting | |
|---|---|
| `command` | How to start the agent |
| `strong` | Another command for the second attempt, such as one with a larger model |
| `hosts` | What it may reach over HTTPS. `*.example.com` covers every name below it |
| `env` | Names of variables that it may see, such as an API key. Put the values into `~/.config/amyrlin.env` |
| `ready` | A command that fails when the agent cannot work now, such as at a usage limit |

Load that file into your shell before you run `amyrlin check` by hand: `set -a; . ~/.config/amyrlin.env; set +a`.

The agent can also start commands of yours outside the sandbox, with the values that you list and no others:

```toml
[commands.restart]
run = ["docker", "restart", "{arg}"]
allow = ["web", "worker"]
minutes = 5
```

## Good to know

- The agent can read its own sign-in, and a host that you list can receive anything the agent knows. List few hosts.
- Your workflows run the agent's code on GitHub. Keep secrets out of workflows that run for branches and pull requests,
  and leave the workflow token at read. `check` tests the second part.
- The agent cannot change `.github/`, `.env` files, `.gitattributes` or `.gitmodules`. Add your deployment scripts to
  `protected`.
- The proof and the reviewer catch honest mistakes, not an agent that sets out to deceive you.
- The sandbox shares the kernel with your machine. Use a virtual machine if you need more than that.
- Ubuntu 23.10 and later may stop bubblewrap from starting. `check` tells you. Add an AppArmor profile for `bwrap`, or
  set `kernel.apparmor_restrict_unprivileged_userns=0`.
- If the agent's command is a link to another folder, add that folder to `mounts` too.
- Write your rules for the agent into `AGENTS.md` in the repository.
- Raise `silence` if your tests run for a long time without output.
- Git LFS and submodules are not supported.

## License

MIT
