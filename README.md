# HalfWild

I wanted to be able to label a bug, go work on another project, and come back to a patch I could review. HalfWild grew out of the dispatcher I run on my own VPS to do that.

HalfWild runs on Linux and gives your coding agents a shared queue in GitHub or GitLab. Label an issue `halfwild`, and it hands the work to Codex CLI, Claude Code, OpenCode, or OpenClaw. You choose which files the agent can edit and which test command the fix has to pass. HalfWild links the resulting pull request or merge request back to the issue. You decide what lands.

## Watch a job survive a restart

Suppose the dispatcher stops just after an agent accepts a job. Should it start another agent when it comes back? Try the demo and watch what happens.

On Linux with Git and Python 3.11 or later, run

```sh
git clone --branch v0.1.0 --depth 1 https://github.com/michael-bowman/halfwild.git
cd halfwild
./install.sh
export PATH="$HOME/.local/bin:$PATH"
halfwild demo
```

The demo hands a simulated issue to a worker, kills the dispatcher, and starts it again. Look for a final `PASS`. The replacement dispatcher finds the original worker, verifies the fix, and records exactly one simulated review. The demo uses temporary state and needs no accounts, credentials, or model calls.

## Give it a real issue

Start with a small fix to an existing file. Say your CLI accepts `--workers 0` and you already have a failing test for it. Give the agent the parser to edit, keep the test outside its allowed paths, and label the issue `halfwild` and `agent:claude`. Claude Code proposes a parser change. HalfWild runs the original test before opening the review.

<details>
<summary>Connect your first GitHub or GitLab repository</summary>

1. **Connect a repository.** With HalfWild installed, add bubblewrap and your chosen agent CLI. From the HalfWild checkout, copy the [example configuration](examples/config.toml) for a first-time setup.

   ```sh
   install -Dm600 examples/config.toml "$HOME/.config/halfwild/config.toml"
   ```

2. **Define the job.** In the config, set the tracker, repository, base branch, agent model, editable paths, and test command. Give the dispatcher its named tracker token through the environment. For a private GitHub repo it needs access to contents, issues, and pull requests. For a private GitLab project it needs repository and API access. Set up the agent’s authenticated profile and runtime mounts using the [adapter guide](docs/adapters.md).

3. **Start the dispatcher.** Run `halfwild doctor` to check the connection, sandbox, and CLI version, then `halfwild serve` to run in the foreground. To run the [systemd user service](examples/halfwild.service) instead, supply the mode-`0600` environment file named in the unit, then run these commands from the checkout.

   ```sh
   install -Dm644 examples/halfwild.service ~/.config/systemd/user/halfwild.service
   systemctl --user daemon-reload
   systemctl --user enable --now halfwild
   ```

4. **Label the issue.** Add `halfwild`. To choose the agent for this job, also add `agent:codex`, `agent:claude`, `agent:opencode`, or `agent:openclaw`. Once the patch passes verification, HalfWild pushes a branch and links the review on the issue.

</details>

## When work has to wait

If issue #18 depends on #12, put `Depends on: #12` in the description of #18. Even with a single worker slot, an unrelated issue can run while #18 waits. Once #12 closes, #18 becomes eligible again. You can also hold an issue with the `halfwild:blocked` label.

Run `halfwild status` to see the queue. Run `halfwild explain example 17` to inspect issue #17 in the configured project named `example`. If the dispatcher can’t establish what happened to a model call, it preserves the run for inspection and waits for you to authorize another attempt. To cancel a job, remove its selection label or close the issue. See the [recovery guide](docs/recovery.md) for what happens to work already in progress.

## What’s been tested

All four agents completed live runs on both GitHub and GitLab. Each run started with a failing test, produced one linked review, and passed the original test in an independent checkout. OpenCode was tested standalone and OpenClaw through its embedded native Claude route. The [compatibility report](docs/compatibility.md) records the versions and operating modes.

The local suite and restart demo run in CI without model credentials. To run the suite from the checkout, use `python3 -m unittest discover -s tests -v`.

[MIT License](LICENSE)
