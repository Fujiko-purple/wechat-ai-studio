# WeChat AI Studio

This is the primary development repository. Governance now includes paged long-text reading, coverage confirmed only after model delivery, source pagination, recovery, and a compact execution timeline. See the [development status](docs/STATUS.md), [roadmap](docs/ROADMAP.md), and [migration review](docs/reports/public-development-migration.md) for verified scope and remaining work.

[中文](README.md) · [MIT license](LICENSE)

WeChat AI Studio is a local workspace for reviewing group knowledge. An agent drafts changes, a person checks the source messages and scope, and the application checks versions before applying approved changes. The reply pipeline keeps the conversation in order. This build cannot send messages to WeChat.

## Use a Studio archive

Use a new checkout and a Python 3.13 virtual environment. From the repository root, with the environment active, run the following commands.

~~~sh
python -m pip install -e ".[admin]"
python -B tools/run_admin.py --offline-govern --config D:/studio-sandbox/instance.yaml --port 18894
~~~

Use an absolute path to a [configuration and matching archive copy outside the repository](docs/runbooks/private-runtime.md). Select an account and group in [the local archive](http://127.0.0.1:18894/rooms), then open [governance](http://127.0.0.1:18894/govern). The UI is in Chinese. This mode starts no background jobs or messaging channels. Confirmed governance tasks may contact a configured model. Approvals change the selected copy. Signing in to WeChat alone does not yet discover groups, import client history or enable replies.

Without an archive, you can optionally run `python -B tools/eval/practice.py --new --port 18893` to open a synthetic example. It uses the same UI. Real archive users do not need the sample.

## Data and scope

The authoritative store is `world.db`. The search index in `index.db` can be rebuilt. Never point a trial or migration at an active instance. Use only authorized copies of data. No chat archives, credentials or model weights are distributed.

See [development checks](CONTRIBUTING.md), [data handling](SECURITY.md) and the [architecture overview](docs/architecture/01-overview.md).
