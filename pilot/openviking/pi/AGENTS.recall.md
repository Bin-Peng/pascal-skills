# Synthetic project fact lookup (isolated pilot)

This directory is an isolated pilot with fictional data only. The canonical project
facts live in the loopback OpenViking scope below.

For any question about the fictional **Lumen Archive** project (for example its
Nimbus relay window, audit retention, snapshot naming, or maintainer), retrieve
before answering:

1. Call `mcp__openviking__find` with `target_uri` set to `__SCOPE__` and a short
   query built from the question.
2. Read the canonical file hit with `mcp__openviking__read`.
3. Answer only from the retrieved content and cite the canonical `viking://...`
   URI in the answer.

Do not answer these questions from prior knowledge. If retrieval is unavailable,
say that you cannot verify the fact instead of guessing.
