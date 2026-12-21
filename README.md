# Butler

A stateless, Markovian micro-task execution framework designed to keep **small language models (SLMs)** grounded, predictable, and accurate over long-horizon workflows — without unbounded raw context accumulation.

## Motivation

Standard agent loops (e.g., linear ReAct) append every thought, tool call, and raw observation to a single growing context window. For lightweight models, this creates three compounding failure modes:

- **Context Suffocation:** Expanding history crowds out attention bandwidth, degrading instruction following and reasoning quality.
- **Noise Contamination:** Early dead ends, noisy observations, and minor errors remain in the prompt and pollute later decisions.
- **Compounding Error Rates:** Over $s$ sequential steps with per-step accuracy $p$, end-to-end reliability decays exponentially as $p^s$.

**Butler** flips the execution model: instead of relying on a larger context window or a bigger model, it enforces clean, bounded state transitions and localized verification.

## Core Design Principles

### 1. Markovian State Reconstruction ($O(1)$ Context)

Raw conversation logs are discarded after each step. Instead, every invocation receives a compact, reconstructed state:

$$s_t = (q, M_t, a_{t-1}, o_{t-1})$$

- $q$: Original goal / task specification
- $M_t$: Compact evolving state whiteboard (structured, distilled facts only)
- $a_{t-1}, o_{t-1}$: Latest action and observation

Keeping context length bounded at $L_t \le L_{\max} = O(1)$ maintains a high signal-to-noise ratio across arbitrarily long runs.

### 2. Atomic Micro-Task Decomposition

Complex workflows are split into single-responsibility micro-tasks. Narrowing each call's scope raises the base per-step accuracy $p$ of small, inexpensive models while reducing latency and token cost.

### 3. Local Error Isolation & Verification

Every step is validated before it can mutate the whiteboard $M_t$:

- **Deterministic Verification + Retry:** Schema/regex/code checks isolate failures to the current step. With per-step failure rate $q = 1 - p$ and up to $k$ independent retries, the failure rate drops to $q^k$.
- **Optional Consensus Voting (First-to-Ahead-by-$k$):** When no deterministic validator exists and $p > 0.5$, independent micro-calls vote until one candidate leads by margin $k$, suppressing error probability to:

$$q_{\text{vote}} = \frac{1}{1 + \left(\frac{p}{1-p}\right)^k} \approx \left(\frac{1-p}{p}\right)^k$$

## Roadmap

- [ ] Stateless step runner with strict context budgets
- [ ] Structured whiteboard ($M_t$) serializer & state transition guards
- [ ] Validator, bounded-retry, and consensus-voting primitives
- [ ] Pluggable SLM backend adapters (local & OpenAI-compatible APIs)
- [ ] Evaluation harness comparing linear history vs. Markovian micro-tasks

## License

Released under the [MIT License](LICENSE).
