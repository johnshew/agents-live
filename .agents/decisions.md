# Decision prompts

Present developer decisions as plain text in the reply; never use a blocking
question tool such as `ask_user`, because a pending form blocks queued steering
messages.

- Research the codebase and docs first; escalate only genuine scope, authority,
  or design choices that cannot be resolved safely from repository evidence.
- Lead with a clear recommendation and explain the benefit, cost, and risk of
  the alternatives in plain language.
- Number open decisions sequentially and keep their numbers stable while open
  (for example `1A` / `1B`). Continue independent, unblocked work while a
  decision is open.

Local precedence: this adds no commit, push, PR, merge, release, deployment, or
runtime authority; those still follow [AGENTS.md](../AGENTS.md) and the release
guides.

<!-- GLP consolidation: 2026-11-26T16:28:17Z; base=b1f634dca39ecaa03774204837a1eca067308f08 -->
