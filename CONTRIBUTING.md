# Contributing

Thanks for helping. Bug reports, provider plugins and fixes are all welcome.

## Before you start

- For a bug, open an issue with the bug form: what you ran, what you expected, what happened, and
  the output of `agent-hopper --version` and `agent-hopper providers`.
- For a larger change (a new command, a change to the setup file), open an issue first so we can
  agree on the shape before you write it.
- A new provider usually belongs in its own package: see [docs/PLUGINS.md](docs/PLUGINS.md).

## Making a change

```bash
git clone https://github.com/ersankavaf/agent-hopper && cd agent-hopper
PYTHONPATH=src python3 -m unittest discover -s tests -t .   # tests: no network, no model calls
uvx ruff check src tests                                     # lint
```

- Read [AGENTS.md](AGENTS.md): it lists the rules of the code base (standard library only,
  provider code stays in `providers/`, never change the user's CLI settings, ...). It is written
  for coding agents, and it is just as true for people.
- Add a test for every fix and feature. Tests must not start a real provider CLI.
- Add a line under `## Unreleased` in [CHANGELOG.md](CHANGELOG.md) for anything users notice.
- Keep `README.md` and `README.tr.md` in step when you change what they describe.
- Commit messages: a short imperative subject line, then why.

Pull requests run the tests on Ubuntu and macOS and ruff. By contributing you agree that your
contribution is licensed under the [MIT License](LICENSE).

## Code of conduct

This project follows the [Contributor Covenant](CODE_OF_CONDUCT.md).
