<!-- SPDX-License-Identifier: Apache-2.0 -->

# Results of the token benchmark

With the quick reference, Diavlos costs about as many tokens as the plain tools. With the longer guide,
it costs more. All 90 runs had a correct result, with and without Diavlos.

[Token benchmark](README.md) describes the tasks, the instructions, and the cost.
[`results.csv`](results.csv) has the counts of each agent.

## How we measured

- **Versions:** the column `Diavlos` has the commit of the command line and of the text that the agent
  got. To repeat a row, check out that commit elsewhere, and pass it with `--checkout`. Except for
  `448f436`, the commits are not on `main`. `git fetch origin refs/pull/53/head refs/pull/61/head` gets
  them.
- **Machine:** Ubuntu 24.04 with tmux 3.4, Python 3.13, and Claude Code 2.1.358. All agents used the same
  Claude model.
- **How often:** 5 runs of each task with each kind of instructions. Several agents worked at the same
  time.
- **Agents:** subagents of one Claude Code session, which started with about 60,000 tokens of context.
  `python -m benchmarks run` starts separate agents with a much smaller context. Each request then costs
  less, so its numbers differ from these, and the comparison can too.
- **Remote host:** `buildbox` was a separate network, process, and file namespace on the same machine,
  not the container of the instructions.

## What the results do not show

- **The short tasks compare with plain tmux.** In `state`, `job`, `hang`, and `remote`, the agents with
  tmux had no tips that save tokens, but the quick reference contains such tips. The other tasks give the
  tips to both.
- **The texts were tuned on these tasks.** We changed the quick reference after we saw how agents used it
  in `forwards` and `pipeline`, and measured it again on the same task. A new task can give a worse
  result.
- **The quick reference is not the same in all tasks.** Compare the commits. Only `pipeline` has the
  latest one.
- **Five runs are few.** The ranges overlap in most comparisons, so a difference of a few percent means
  nothing.
- **Leftovers are not part of the cost.** In `pipeline`, each agent with tmux left 15 to 21 log files. The
  agents with Diavlos left none.
- **Not measured:** another tool of this kind, an agent that writes a Python program with Diavlos,
  another model, and a first agent that is killed. In the tasks with two agents, the first one stops
  because its prompt says so.

## Tables

Each cell has the median, and the range in parentheses. A run with two agents counts as one.

### state, model larger

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux-plain | - | 83,456 (81,613 to 84,538) |  | 10 (10 to 10) | 7,418 (6,894 to 8,282) | 1,837 (1,686 to 1,857) | 30 (26 to 46) | 5 of 5 |
| guide | 448f436 | 99,465 (98,310 to 106,950) | +19% | 11 (11 to 11) | 11,850 (11,610 to 17,240) | 1,877 (1,813 to 2,054) | 26 (24 to 29) | 5 of 5 |
| quick-reference | 4023c07 | 85,923 (84,657 to 86,786) | +3% | 10 (10 to 10) | 8,204 (7,538 to 8,389) | 1,888 (1,868 to 2,027) | 23 (21 to 30) | 5 of 5 |

### job, model larger

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux-plain | - | 35,526 (34,295 to 42,120) |  | 4 (4 to 5) | 4,547 (4,402 to 4,608) | 942 (789 to 1,031) | 131 (129 to 132) | 5 of 5 |
| guide | 448f436 | 55,910 (55,114 to 57,641) | +57% | 6 (6 to 6) | 8,938 (8,849 to 9,663) | 1,178 (1,026 to 1,283) | 131 (131 to 133) | 5 of 5 |
| quick-reference | 4023c07 | 36,740 (36,310 to 39,368) | +3% | 4 (4 to 4) | 5,549 (5,394 to 6,099) | 893 (848 to 1,284) | 130 (129 to 132) | 5 of 5 |

### hang, model larger

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux-plain | - | 59,557 (52,688 to 64,677) |  | 5 (5 to 6) | 10,861 (10,008 to 19,545) | 1,410 (1,371 to 1,577) | 22 (20 to 25) | 5 of 5 |
| guide | 448f436 | 77,529 (66,165 to 89,370) | +30% | 7 (5 to 8) | 19,485 (14,962 to 21,730) | 1,692 (1,675 to 1,974) | 29 (24 to 34) | 5 of 5 |
| quick-reference | 4023c07 | 56,569 (52,531 to 66,766) | -5% | 5 (5 to 6) | 12,740 (9,663 to 13,746) | 1,591 (1,425 to 1,974) | 25 (23 to 29) | 5 of 5 |

### remote, model larger

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux-plain | - | 38,287 (36,762 to 45,128) |  | 4 (4 to 5) | 5,380 (4,905 to 5,766) | 1,341 (1,151 to 1,578) | 64 (61 to 70) | 5 of 5 |
| guide | 448f436 | 52,507 (50,779 to 60,554) | +37% | 5 (5 to 6) | 9,842 (9,348 to 10,642) | 1,563 (1,330 to 1,620) | 65 (61 to 71) | 5 of 5 |
| quick-reference | 4023c07 | 42,074 (40,223 to 50,110) | +10% | 4 (4 to 5) | 6,523 (6,245 to 7,005) | 1,689 (1,411 to 1,846) | 66 (61 to 69) | 5 of 5 |

### long, model larger

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 254,373 (248,780 to 260,685) |  | 33 (33 to 34) | 9,803 (9,164 to 12,350) | 3,940 (3,726 to 4,475) | 78 (73 to 81) | 5 of 5 |
| quick-reference | 9c9edc8 | 260,932 (249,755 to 276,833) | +3% | 33 (32 to 33) | 11,539 (9,929 to 13,648) | 4,279 (3,823 to 6,183) | 74 (64 to 92) | 5 of 5 |

### forwards, model larger

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 97,900 (84,070 to 107,449) |  | 8 (7 to 9) | 20,466 (18,947 to 21,197) | 3,831 (3,100 to 4,260) | 58 (48 to 61) | 5 of 5 |
| quick-reference | fb1f30d | 92,999 (90,778 to 128,842) | -5% | 9 (9 to 13) | 15,501 (14,693 to 18,117) | 3,062 (2,837 to 4,214) | 64 (41 to 65) | 5 of 5 |

### pipeline, model larger

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 94,096 (92,683 to 102,043) |  | 9 (8 to 9) | 20,098 (16,547 to 24,415) | 3,029 (2,575 to 3,138) | 66 (63 to 71) | 5 of 5 |
| quick-reference | 24f6564 | 93,151 (92,156 to 94,096) | -1% | 10 (10 to 10) | 14,293 (13,981 to 15,486) | 2,078 (2,031 to 2,258) | 62 (58 to 70) | 5 of 5 |
