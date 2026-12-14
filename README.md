<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/public/figures/legoflow-wordmark-dark.svg">
    <img alt="LegoFlow" src="docs/public/figures/legoflow-wordmark-light.svg" width="380">
  </picture>
</p>

<p align="center"><b>Easy and Interactive Code Data Engineering</b></p>

<p align="center">
  <a href="https://legoflow-docs.intellegox.net/docs"><img src="docs/public/figures/icon-docs.svg" height="15" alt=""> Docs</a>
  &nbsp;·&nbsp;
  <a href="https://huggingface.co/Lego-X"><img src="docs/public/figures/icon-huggingface.svg" height="15" alt=""> HuggingFace</a>
  &nbsp;·&nbsp;
  <a href="https://intellegox.net/blog/legoflow/"><img src="docs/public/figures/icon-blog.svg" height="15" alt=""> Blog</a>
  &nbsp;·&nbsp;
  <a href="https://intellegox.net/"><img src="docs/public/figures/icon-legox.svg" height="15" alt=""> LegoX</a>
  &nbsp;·&nbsp;
  <a href="LICENSE"><img src="docs/public/figures/icon-license.svg" height="15" alt=""> License</a>
  &nbsp;·&nbsp;
  <a href="./README_zh.md"><img src="docs/public/figures/icon-lang.svg" height="15" alt=""> ZH</a>
</p>

---



## About

Coding is the core capability of modern LLMs, yet producing high-quality coding data remains surprisingly complex, involving a long pipeline of repository discovery, task verification, trajectory rollout, training, and evaluation. LegoFlow is an easy and interactive framework for code-data engineering. Highlights include:

- **Agent-native workflows**: LegoFlow packages every procedure, from repository and PR collection through task verification, trajectory rollout, training, and evaluation, as a standard plugin skill that coding agents such as Claude Code or Codex can invoke directly.
- **Open-source tasks and trajectories**: We release [**LegoFlow-SWE**](https://huggingface.co/datasets/Lego-X/LegoFlow-SWE), containing **5,000 tasks** carefully filtered from 12M PRs and covering 8 programming languages and 20 task tags. We also release **2,780 successful trajectories**. Training `Qwen3.5-35B-A3B-Base` on only 1K samples reaches **48.8% on SWE-bench Pro**.
- **Toward recursive self-improvement**: With minimal human intervention, LegoFlow can run the complete pipeline, evaluate results, and adjust its strategies. Across two iterations, it improves `Qwen3.5-35B-A3B-Base` from **7.6% to 64.4% on SWE-bench Verified**.



## News

🔥 **2026-12-15**: We released [ProgramGen](https://github.com/LegoX/ProgramGen), a scalable pipeline that turns real-world repositories into verified long-horizon coding environments, featuring **6,122 tasks, 2,585 teacher trajectories, and ProgramGen-27B**.

🔥 **2026-10-24**: [Terminal-Lego](https://github.com/LegoX/Terminal-Lego) is now supported on LegoFlow through the [`terminal-curator`](blocks/terminal-curator/README.md) block. An updated batch of data is coming soon on Hugging Face.

🔥 **2026-09-10**: We released LegoFlow v0.1, the initial version of a fully agentic pipeline for software-engineering data.

## Architecture

![LegoFlow block tree](docs/public/figures/my-version-coding-repos-expandable.png)

LegoFlow follows the tree structure of **blocks**. The root orchestrates five children, with SWE and terminal task producers feeding the same downstream pipeline:


| Block | Role |
| ----- | ---- |
| [`curator`](https://legoflow-docs.intellegox.net/docs/blocks/curator/getting-started) | Curates verified SWE tasks from GitHub pull requests |
| [`terminal-curator`](blocks/terminal-curator/README.md) | Builds bounded Harbor terminal-task batches from Stack Overflow, questions JSON, or local candidates; requires Oracle=1 and NOP=0 before Tracer or Evaluator hand-off |
| [`tracer`](https://legoflow-docs.intellegox.net/docs/blocks/tracer/getting-started) | Collects high-quality trajectories with verified rewards, across multiple coding scaffolds |
| [`trainer`](https://legoflow-docs.intellegox.net/docs/blocks/trainer/getting-started) | Converts rollout traces into training-ready formats and launches end-to-end training |
| [`evaluator`](https://legoflow-docs.intellegox.net/docs/blocks/evaluator/getting-started) | Measures checkpoints on coding benchmarks, with rubric and tag level analysis |


> [!NOTE]
> We have a clear definition of **block**. It plays a particular role in the workflow, following the same layout and file structure. A block maintains the relevant repositories (`repos/`), configuration (`config.yaml`) and run scripts (`scripts/`), manages its output in `artifacts/`, and communicates with its adjacent blocks. See [What is a Block](https://legoflow-docs.intellegox.net/docs/development/block-design) for more details.

## Released Datasets

We will keep this section updated as LegoFlow releases new tasks and trajectories:

- <a href="https://huggingface.co/datasets/Lego-X/LegoFlow-SWE"><img src="docs/public/figures/icon-huggingface.svg" height="16" align="absmiddle" alt=""> <b>LegoFlow-SWE</b></a> — Built from more than **12M candidate PRs**, with **5,000 verified tasks** and **9,767 rollouts**, including **2,780 successful trajectories**. With 1K training samples, `Qwen3.5-35B-A3B` reaches **70.2% on SWE-bench Verified**, **48.8% on SWE-bench Pro**, and **57.0% on SWE-bench Multilingual**.


## Quick Start

### Prerequisites

- **Claude Code or Codex CLI** — coding agents that operate LegoFlow through its plugin skills. Claude Code is recommended.
- **An OpenAI-compatible LLM endpoint** — required by Curator, Tracer and Evaluator.
- **GitHub token(s)** — supplied through `GITHUB_TOKENS`, for Curator's PR collection.
- **Docker** — every task and every rollout runs in a container.
- **A GPU node** — only if you train, or serve a checkpoint yourself. Validated on one node with 8× H800 80GB; multi-node is not wired up.
- **Docker and Cloudflare credentials** — optional, for authenticated image pulls and for publishing dashboards.

What each one is for is spelled out in [Getting Started](https://legoflow-docs.intellegox.net/docs/getting-started). Each block has its own dependent environment, which can be set up automatically following the corresponding guides.

### Environment Setup

#### 1. Clone the code repository.

```bash
git clone --recurse-submodules https://github.com/LegoX/LegoFlow LegoFlow
cd LegoFlow
```

#### 2. Install the plugins for coding agents.

##### Claude Code

```bash
claude plugin marketplace add ./.claude/plugins
claude plugin marketplace add ./blocks/curator/.claude/plugins
claude plugin marketplace add ./blocks/terminal-curator/.claude/plugins
claude plugin marketplace add ./blocks/tracer/.claude/plugins
claude plugin marketplace add ./blocks/trainer/.claude/plugins
claude plugin marketplace add ./blocks/evaluator/.claude/plugins

claude plugin install root@root-block
claude plugin install curator@curator-block
claude plugin install terminal-curator@terminal-curator-block
claude plugin install tracer@tracer
claude plugin install trainer@trainer-block
claude plugin install evaluator@evaluator-block
```

Run `/reload-plugins` afterwards so the skills load. See [Getting Started](https://legoflow-docs.intellegox.net/docs/getting-started) for the complete usage guide.

##### Codex

LegoFlow also provides Codex plugins under `plugins/`, which wrap the Claude Code skills. Register the repository root as a local Codex marketplace and install the plugins:

```bash
codex plugin marketplace add .
codex plugin add root@legoflow
codex plugin add curator@legoflow
codex plugin add terminal-curator@legoflow
codex plugin add tracer@legoflow
codex plugin add trainer@legoflow
codex plugin add evaluator@legoflow
```

Restart Codex after installation. Use native Codex skills such as `$<block>:<skill>`, for example `$curator:check`.

### Example Usages

Users can trigger individual blocks for a particular purpose, or jointly run multiple blocks for a more complicated pipeline.

#### Running Individual Blocks

Every block has clear roles and functions. Users can easily trigger these blocks with their pre-defined skills. In general, the steps to trigger a block include:

| Workflow | Claude Code | Codex |
| --- | --- | --- |
| Setup | `/<block>:setup` | `$<block>:setup` |
| Check | `/<block>:check` | `$<block>:check` |
| Run | `/<block>:run` | `$<block>:run` |
| Dashboard | `/<block>:dashboard` | `$<block>:dashboard` |

The setup skill prepares dependencies and fills in `config.yaml`; check validates the configuration and performs a preflight; run does the work and archives intermediate output to `artifacts/`; and dashboard helps monitor progress and status.

The detailed guides to each individual block can be found at [docs](https://legoflow-docs.intellegox.net/docs/running-blocks/block-by-block).

For terminal tasks, fill `blocks/terminal-curator/config.yaml` and use
`/terminal-curator:{setup,check,run,dashboard}` in Claude Code or the matching
`$terminal-curator:<skill>` in Codex. Supply API keys through environment
variables. Set Tracer's `task_source.local_block: terminal-curator` with
`provider: local` and `terminal_tasks_dir: ../terminal-curator/artifacts/tasks`.
The verified `verifiable_tasks.txt` manifest gates rollout; existing SWE
workflows keep `local_block: curator` by default. See the
[terminal configuration guide](blocks/terminal-curator/docs/content/docs/usage/configuration.mdx).

Use `/root:run` (Codex: `$root:run`) for terminal orchestration: the producer
skill audits instructions, tests, and the reference solution, records corrections,
and repeats fresh Oracle/NOP checks before hand-off. The legacy
`bash scripts/start.sh` refuses an implicit terminal-to-Tracer chain. Explicit
`--terminal-curator-only`, agent audit/revalidation, then `--tracer-only` remain
available; the SWE helper keeps its Python `create_py.sh` launcher.
Private complete profiles selected by `TERMINAL_CURATOR_CONFIG`, `TRAJGEN_CONFIG`,
and `EVAL_CONFIG` are honored throughout root skills; relative profile filenames
resolve from their block directory.

The publication also exports a native `terminal-curator@1.0` registry for
Evaluator. Select `registry_path:
../terminal-curator/artifacts/tasks/registry.json`, with `no_hack: false` and
`job_analysis.enabled: false`. See the
[Evaluator hand-off](blocks/terminal-curator/docs/content/docs/usage/downstream-handoff.mdx#evaluator)
for the complete task-source snippet.

#### Running Multiple Blocks

Users can also customize the workflow by running multiple blocks. Step-by-step guidance is in [Running the Full Pipeline](https://legoflow-docs.intellegox.net/docs/running-blocks/full-pipeline).

For example, our previous run with all four blocks shows that Curator built 4,166 verified Python tasks, Tracer solved 915 of them, 512 trajectories were selected for training, and the resulting fine-tune lifted `Qwen3.5-35B-A3B-Base` from **7.6% to 64.4%** on SWE-bench Verified. More details are recorded in the [blog](https://intellegox.net/blog/legoflow/).

## Contributing

We welcome all developers to use, improve and contribute to LegoFlow. Issues and pull requests go on [GitHub](https://github.com/LegoX/LegoFlow). For more details, please refer to the [Development guide](https://legoflow-docs.intellegox.net/docs/development).

## Citation

```bibtex
@misc{legoflow2026,
  title  = {LegoFlow: Easy and Interactive Code Data Engineering},
  author = {LegoX Team},
  year   = {2026},
  url    = {https://intellegox.net/blog/legoflow/}
}
```


## Acknowledgements

LegoFlow builds on [Harbor](https://www.harborframework.com/) for isolated task execution,
[LLaMA-Factory](https://github.com/hiyouga/LLaMA-Factory) and [DeepSpeed](https://github.com/deepspeedai/DeepSpeed) for training,
[LiteLLM](https://github.com/BerriAI/litellm) for trajectory capture,
[vLLM](https://github.com/vllm-project/vllm) for serving local checkpoints,
[Claude Code](https://claude.com/claude-code) and the Claude Agent SDK for agent operation,
and [Fumadocs](https://fumadocs.dev/) for the documentation site.

## Roadmap

- [x] **TerminalBench**: Extend the `terminal-curator` integration of [Terminal-Lego](https://intellegox.net/blog/terminal-lego/) with broader task sources and coverage for [Terminal-Bench 3.0](https://www.tbench.ai/news/terminal-bench-3-0) and [Terminal-Bench 4.0](https://www.tbench.ai/news/terminal-bench-4-0).
- [x] **ProgramBench and NL2Repo**: Mine more complex, long-horizon software-engineering tasks that begin with either an executable program or a natural-language requirement.
- [ ] **Recursive self-improvement**: Use block execution feedback to support more general, long-running self-improving systems.

These extensions will follow the standard [Harbor task format](https://www.harborframework.com/docs/tasks) and LegoFlow's block structure so their artifacts remain easy to share across organizations and developer communities.

## License

Apache License 2.0. See [LICENSE](LICENSE).
