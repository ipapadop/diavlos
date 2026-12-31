<!-- SPDX-License-Identifier: Apache-2.0 -->

# Results of the token benchmark

With the quick reference that is in the docs, Diavlos costs about as many tokens as the plain tools.
With the longer guide, and with most of the earlier texts, it costs more. All 145 runs had a correct
result, with and without Diavlos.

[Token benchmark](README.md) describes the tasks, the instructions, and the cost.
[`results.csv`](results.csv) has the counts of each agent.

## How we measured

- **When and where:** 30 and 31 December 2026, on Ubuntu 24.04 with tmux 3.4, Python 3.13, and Claude
  Code 2.1.358. All agents used the same Claude model.
- **How often:** 5 runs of each task with each kind of instructions. Several agents worked at the same
  time.
- **Agents:** subagents of one Claude Code session, which started with about 60,000 tokens of context.
  `python -m benchmarks run` starts separate agents with a much smaller context. Each request then costs
  less, so its numbers differ from these, and the comparison can too.
- **Remote host:** `buildbox` was a separate network, process, and file namespace on the same machine,
  not the container of the instructions.

The column `Diavlos` names the version of the command line:

| Name | Version |
|---|---|
| `before-limit` | Before `--max-lines`. `exec`, `wait`, and `logs` printed all output. |
| `limit-40`, `limit-20` | Drafts that printed at most 40 or 20 lines by default. We did not keep this default. |
| `max-lines` | With `--max-lines`, which is off by default, and with names in place of handles |
| `status-draft`, `status` | With the first draft of `diavlos-cli status`, and with the one in the repository |

`quick-4` is the quick reference in the docs at the commit that added this page.

## What the results do not show

- **The short tasks compare with plain tmux.** In `state`, `job`, `hang`, and `remote`, the agents with
  tmux had no tips that save tokens, but `quick-1` contains such tips. The other tasks give the tips to
  both.
- **The texts were tuned on these tasks.** We changed the quick reference after we saw how agents used it
  in `forwards` and `pipeline`, and measured it again on the same task. A new task can give a worse
  result.
- **`quick-4` was measured only in `pipeline`.**
- **Five runs are few.** The ranges overlap in most comparisons, so a difference of a few percent means
  nothing.
- **Leftovers are not part of the cost.** In `pipeline`, each agent with tmux left 15 to 21 log files. The
  agents with Diavlos left none.
- **Not measured:** another tool of this kind, an agent that writes a Python program with Diavlos,
  another model, and a first agent that is killed. In the tasks with two agents, the first one stops
  because its prompt says so.

## Tables

Each cell has the median, and the range in parentheses. A run with two agents counts as one.

### state

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux-plain | - | 83,456 (81,613 to 84,538) |  | 10 (10 to 10) | 7,418 (6,894 to 8,282) | 1,837 (1,686 to 1,857) | 30 (26 to 46) | 5 of 5 |
| guide | before-limit | 99,465 (98,310 to 106,950) | +19% | 11 (11 to 11) | 11,850 (11,610 to 17,240) | 1,877 (1,813 to 2,054) | 26 (24 to 29) | 5 of 5 |
| compact | before-limit | 84,646 (84,233 to 87,277) | +1% | 10 (10 to 10) | 7,788 (7,582 to 9,031) | 1,936 (1,766 to 1,984) | 25 (24 to 29) | 5 of 5 |
| quick-1 | before-limit | 85,923 (84,657 to 86,786) | +3% | 10 (10 to 10) | 8,204 (7,538 to 8,389) | 1,888 (1,868 to 2,027) | 23 (21 to 30) | 5 of 5 |

### job

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux-plain | - | 35,526 (34,295 to 42,120) |  | 4 (4 to 5) | 4,547 (4,402 to 4,608) | 942 (789 to 1,031) | 131 (129 to 132) | 5 of 5 |
| guide | before-limit | 55,910 (55,114 to 57,641) | +57% | 6 (6 to 6) | 8,938 (8,849 to 9,663) | 1,178 (1,026 to 1,283) | 131 (131 to 133) | 5 of 5 |
| compact | before-limit | 42,927 (42,393 to 43,550) | +21% | 5 (5 to 5) | 5,087 (4,955 to 5,336) | 1,019 (947 to 1,077) | 129 (128 to 133) | 5 of 5 |
| quick-1 | before-limit | 36,740 (36,310 to 39,368) | +3% | 4 (4 to 4) | 5,549 (5,394 to 6,099) | 893 (848 to 1,284) | 130 (129 to 132) | 5 of 5 |

### hang

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux-plain | - | 59,557 (52,688 to 64,677) |  | 5 (5 to 6) | 10,861 (10,008 to 19,545) | 1,410 (1,371 to 1,577) | 22 (20 to 25) | 5 of 5 |
| guide | before-limit | 77,529 (66,165 to 89,370) | +30% | 7 (5 to 8) | 19,485 (14,962 to 21,730) | 1,692 (1,675 to 1,974) | 29 (24 to 34) | 5 of 5 |
| compact | before-limit | 69,370 (59,415 to 74,150) | +16% | 6 (5 to 7) | 15,758 (13,460 to 17,252) | 1,643 (1,390 to 1,758) | 28 (25 to 34) | 5 of 5 |
| quick-1 | before-limit | 56,569 (52,531 to 66,766) | -5% | 5 (5 to 6) | 12,740 (9,663 to 13,746) | 1,591 (1,425 to 1,974) | 25 (23 to 29) | 5 of 5 |

### remote

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux-plain | - | 38,287 (36,762 to 45,128) |  | 4 (4 to 5) | 5,380 (4,905 to 5,766) | 1,341 (1,151 to 1,578) | 64 (61 to 70) | 5 of 5 |
| guide | before-limit | 52,507 (50,779 to 60,554) | +37% | 5 (5 to 6) | 9,842 (9,348 to 10,642) | 1,563 (1,330 to 1,620) | 65 (61 to 71) | 5 of 5 |
| compact | before-limit | 46,283 (38,082 to 46,821) | +21% | 5 (4 to 5) | 5,877 (5,649 to 6,207) | 1,433 (1,144 to 1,573) | 64 (59 to 66) | 5 of 5 |
| quick-1 | before-limit | 42,074 (40,223 to 50,110) | +10% | 4 (4 to 5) | 6,523 (6,245 to 7,005) | 1,689 (1,411 to 1,846) | 66 (61 to 69) | 5 of 5 |

### long

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 254,373 (248,780 to 260,685) |  | 33 (33 to 34) | 9,803 (9,164 to 12,350) | 3,940 (3,726 to 4,475) | 78 (73 to 81) | 5 of 5 |
| quick-1 | before-limit | 277,021 (255,639 to 279,540) | +9% | 33 (32 to 34) | 12,363 (10,809 to 13,891) | 6,494 (4,900 to 7,023) | 95 (73 to 100) | 5 of 5 |
| compact | before-limit | 293,330 (263,413 to 316,687) | +15% | 32 (32 to 33) | 20,379 (11,793 to 25,788) | 6,495 (3,628 to 6,799) | 84 (82 to 92) | 5 of 5 |
| quick-1-limit-40 | limit-40 | 286,598 (272,760 to 296,767) | +13% | 33 (33 to 36) | 17,656 (13,040 to 19,008) | 5,700 (3,845 to 5,999) | 89 (82 to 94) | 5 of 5 |
| quick-1-limit-20 | limit-20 | 287,857 (267,506 to 300,491) | +13% | 35 (33 to 36) | 16,082 (14,903 to 17,548) | 5,368 (3,721 to 6,572) | 90 (82 to 104) | 5 of 5 |
| compact-limit-20 | limit-20 | 299,142 (290,556 to 315,338) | +18% | 36 (34 to 37) | 19,147 (16,222 to 20,527) | 5,376 (3,897 to 6,657) | 97 (86 to 103) | 5 of 5 |
| quick-1 | max-lines | 273,297 (259,300 to 279,922) | +7% | 33 (33 to 33) | 12,982 (10,887 to 14,122) | 5,884 (3,920 to 6,899) | 83 (73 to 92) | 5 of 5 |
| quick-2 | max-lines | 260,932 (249,755 to 276,833) | +3% | 33 (32 to 33) | 11,539 (9,929 to 13,648) | 4,279 (3,823 to 6,183) | 74 (64 to 92) | 5 of 5 |

### forwards

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 97,900 (84,070 to 107,449) |  | 8 (7 to 9) | 20,466 (18,947 to 21,197) | 3,831 (3,100 to 4,260) | 58 (48 to 61) | 5 of 5 |
| quick-2 | max-lines | 116,848 (106,890 to 141,268) | +19% | 11 (10 to 13) | 21,051 (19,848 to 30,367) | 3,457 (3,279 to 4,018) | 60 (49 to 66) | 5 of 5 |
| quick-3 | max-lines | 92,999 (90,778 to 128,842) | -5% | 9 (9 to 13) | 15,501 (14,693 to 18,117) | 3,062 (2,837 to 4,214) | 64 (41 to 65) | 5 of 5 |

### pipeline

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 94,096 (92,683 to 102,043) |  | 9 (8 to 9) | 20,098 (16,547 to 24,415) | 3,029 (2,575 to 3,138) | 66 (63 to 71) | 5 of 5 |
| quick-3 | max-lines | 112,603 (97,730 to 122,850) | +20% | 12 (10 to 12) | 18,877 (16,744 to 23,959) | 2,653 (2,445 to 2,714) | 72 (67 to 74) | 5 of 5 |
| quick-4-draft | status-draft | 108,703 (93,205 to 117,409) | +16% | 12 (10 to 13) | 14,911 (14,522 to 15,415) | 2,728 (2,170 to 2,742) | 66 (60 to 74) | 5 of 5 |
| quick-4 | status | 93,151 (92,156 to 94,096) | -1% | 10 (10 to 10) | 14,293 (13,981 to 15,486) | 2,078 (2,031 to 2,258) | 62 (58 to 70) | 5 of 5 |
