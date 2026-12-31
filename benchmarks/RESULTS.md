<!-- SPDX-License-Identifier: Apache-2.0 -->

# Results of the token benchmark

We ran ten tasks with two models, 400 runs in total, to compare an agent that uses Diavlos with one that
uses tmux, `ssh`, and `scp`. All runs reached the right result, with and without Diavlos.

- **Diavlos costs less when work outlives one agent.** In `forwards`, `pipeline`, and `killed`, where a
  second agent takes over several jobs, it cost 13% to 35% less with both models. The record of the
  session tells the second agent what is there.
- **Simple tasks cost about the same.** In most of them, the difference is within the noise.
- **Diavlos costs more in `long` and `matrix` with the larger model**, 29% and 27%. In `long`, most
  agents with Diavlos wrote the program, the session, and a timeout in each of the thirty calls, but all
  agents with tmux wrote a short script first. In `matrix`, the agents with Diavlos printed more, and
  most made another call to end the session or to see that it had ended.

The table has the median cost with Diavlos compared with tmux:

| Task | Model larger | Model smaller |
|---|---:|---:|
| `state` | -7% | +4% |
| `job` | +6% | -14% |
| `hang` | -11% | +11% |
| `long` | +29% | +11% |
| `remote` | +0% | -8% |
| `forwards` | -27% | -13% |
| `pipeline` | -35% | -17% |
| `killed` | -26% | -28% |
| `service` | -22% | -1% |
| `matrix` | +27% | +5% |

A permutation test finds a clear difference (p < 0.05) in `forwards`, `pipeline`, and `killed` with both
models, in `service`, `long`, and `matrix` with the larger one, and in `job` with the smaller one. Treat
the others as equal. With 20 comparisons, one can look clear by chance.

[Token benchmark](README.md) describes the tasks, the instructions, and the cost.
[`results.csv`](results.csv) has the counts of each agent.

## How we measured

- **Versions:** all runs used the command line and the quick reference of commit `35e5700`.
  `git fetch origin refs/pull/63/head` gets it. Pass a checkout of it with `--checkout` to repeat a run.
- **Fair instructions:** both kinds of agents got tips that save tokens, such as to use few calls.
- **How often:** 10 runs of each task with each model and each kind of instructions.
- **Models:** a larger and a smaller Claude model of the same generation, each with Claude Code 2.1.358
  and about 6,000 to 8,600 tokens of context at the start.
- **Isolation:** each combination of a task and a model ran one agent at a time, in a process namespace
  of its own and with a remote host of its own. Eight combinations ran at the same time.
- **Checks:** two checks first rejected 4 right answers, 3 of them with tmux. We corrected the checks and
  repeated them on the saved answers.
- **Machine:** Ubuntu 24.04 with tmux 3.4 and Python 3.13.

## Scope and limits

- **Only `service` and `matrix` are new to the text.** We improved the quick reference after we saw
  agents work on the other tasks. We wrote these two after its last change. They show both directions:
  22% less and 27% more with the larger model, and no clear difference with the smaller one.
- **Small differences mean nothing.** The ranges of most tasks overlap.
- **The cost counts tokens only.** It leaves out files and processes that an agent leaves behind.
- **Not measured yet:** the longer guide, a Python program that uses Diavlos, other tools of this kind,
  and models of other vendors.

## Tables

Each cell has the median, and the range in parentheses. A run with two agents counts as one. In `killed`,
the cost includes what the first agent used until it was killed.

### state, model larger

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 23,568 (18,411 to 46,553) |  | 9 (9 to 12) | 4,324 (3,460 to 9,855) | 1,994 (1,444 to 4,157) | 24 (20 to 602) | 10 of 10 |
| quick-reference | 35e5700 | 21,819 (19,991 to 22,728) | -7% | 9 (9 to 9) | 3,928 (3,214 to 4,292) | 1,700 (1,558 to 1,801) | 22 (21 to 22) | 10 of 10 |

### state, model smaller

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 23,721 (22,571 to 26,048) |  | 9 (9 to 9) | 4,450 (4,137 to 5,253) | 2,214 (1,799 to 2,475) | 28 (20 to 38) | 10 of 10 |
| quick-reference | 35e5700 | 24,588 (22,502 to 26,050) | +4% | 10 (9 to 10) | 4,434 (3,915 to 5,010) | 1,813 (1,608 to 2,022) | 21 (19 to 23) | 10 of 10 |

### job, model larger

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 8,302 (6,683 to 12,086) |  | 2 (2 to 3) | 1,746 (1,403 to 2,228) | 1,002 (750 to 1,478) | 132 (129 to 137) | 10 of 10 |
| quick-reference | 35e5700 | 8,767 (6,653 to 15,643) | +6% | 3 (2 to 4) | 1,588 (1,307 to 2,960) | 879 (718 to 1,759) | 133 (130 to 264) | 10 of 10 |

### job, model smaller

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 9,393 (7,965 to 10,928) |  | 2 (2 to 3) | 1,729 (1,569 to 2,014) | 1,204 (768 to 1,311) | 130 (128 to 131) | 10 of 10 |
| quick-reference | 35e5700 | 8,078 (7,110 to 10,549) | -14% | 2 (2 to 3) | 1,536 (1,242 to 1,873) | 896 (736 to 1,161) | 130 (129 to 132) | 10 of 10 |

### hang, model larger

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 23,802 (15,358 to 30,182) |  | 3 (3 to 4) | 8,860 (3,894 to 15,018) | 2,036 (1,648 to 2,299) | 26 (21 to 28) | 10 of 10 |
| quick-reference | 35e5700 | 21,209 (18,197 to 29,308) | -11% | 4 (4 to 4) | 9,164 (6,863 to 14,235) | 1,148 (1,060 to 1,414) | 18 (16 to 21) | 10 of 10 |

### hang, model smaller

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 31,809 (21,522 to 42,314) |  | 4 (4 to 7) | 8,632 (6,173 to 18,155) | 3,101 (2,043 to 4,134) | 32 (23 to 40) | 10 of 10 |
| quick-reference | 35e5700 | 35,348 (25,820 to 59,345) | +11% | 6 (6 to 8) | 12,892 (6,237 to 27,461) | 2,330 (1,798 to 3,144) | 28 (21 to 37) | 10 of 10 |

### long, model larger

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 61,050 (57,074 to 63,483) |  | 32 (31 to 32) | 7,112 (6,624 to 7,502) | 4,130 (3,459 to 4,293) | 70 (64 to 88) | 10 of 10 |
| quick-reference | 35e5700 | 78,730 (57,036 to 84,677) | +29% | 32 (31 to 35) | 9,716 (5,934 to 10,383) | 5,706 (3,119 to 6,751) | 86 (70 to 91) | 10 of 10 |

### long, model smaller

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 81,768 (75,948 to 132,017) |  | 34 (32 to 38) | 11,142 (8,989 to 16,844) | 5,554 (4,987 to 11,420) | 102 (64 to 153) | 10 of 10 |
| quick-reference | 35e5700 | 90,423 (86,252 to 98,483) | +11% | 33 (33 to 36) | 11,476 (10,877 to 13,440) | 6,521 (5,706 to 6,824) | 68 (65 to 80) | 10 of 10 |

### remote, model larger

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 12,540 (11,325 to 18,246) |  | 2 (2 to 3) | 2,145 (1,940 to 3,210) | 1,726 (1,520 to 2,441) | 64 (62 to 70) | 10 of 10 |
| quick-reference | 35e5700 | 12,493 (11,255 to 15,308) | +0% | 3 (3 to 4) | 2,554 (2,240 to 3,186) | 1,367 (1,219 to 1,667) | 61 (59 to 65) | 10 of 10 |

### remote, model smaller

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 14,721 (11,209 to 18,979) |  | 3 (2 to 4) | 2,320 (1,706 to 2,962) | 1,976 (1,564 to 2,467) | 62 (58 to 71) | 10 of 10 |
| quick-reference | 35e5700 | 13,515 (10,424 to 15,153) | -8% | 3 (3 to 3) | 2,384 (1,726 to 3,551) | 1,614 (1,171 to 1,703) | 60 (55 to 61) | 10 of 10 |

### forwards, model larger

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 34,419 (30,326 to 39,141) |  | 6 (5 to 6) | 9,718 (6,803 to 11,382) | 3,680 (3,176 to 4,171) | 68 (62 to 84) | 10 of 10 |
| quick-reference | 35e5700 | 25,100 (20,743 to 29,133) | -27% | 8 (7 to 9) | 5,202 (4,423 to 8,842) | 2,254 (1,883 to 2,445) | 62 (57 to 66) | 10 of 10 |

### forwards, model smaller

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 32,946 (27,021 to 38,122) |  | 7 (5 to 9) | 8,092 (6,012 to 9,314) | 3,438 (3,037 to 4,208) | 68 (62 to 76) | 10 of 10 |
| quick-reference | 35e5700 | 28,585 (24,456 to 32,670) | -13% | 9 (8 to 10) | 5,293 (4,522 to 6,360) | 2,786 (2,396 to 3,290) | 62 (58 to 66) | 10 of 10 |

### pipeline, model larger

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 28,519 (25,482 to 30,992) |  | 7 (6 to 7) | 8,044 (6,111 to 10,524) | 2,660 (2,364 to 2,824) | 74 (70 to 76) | 10 of 10 |
| quick-reference | 35e5700 | 18,556 (17,071 to 19,596) | -35% | 7 (7 to 7) | 3,961 (3,483 to 4,501) | 1,506 (1,410 to 1,745) | 66 (66 to 68) | 10 of 10 |

### pipeline, model smaller

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 28,753 (25,369 to 32,006) |  | 8 (7 to 9) | 6,437 (5,597 to 8,374) | 2,879 (2,544 to 3,308) | 74 (65 to 84) | 10 of 10 |
| quick-reference | 35e5700 | 23,884 (17,938 to 26,325) | -17% | 8 (6 to 9) | 5,224 (4,354 to 6,402) | 1,981 (1,388 to 2,466) | 68 (62 to 70) | 10 of 10 |

### killed, model larger

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 33,274 (26,204 to 64,101) |  | 5 (4 to 6) | 8,632 (6,194 to 13,255) | 3,512 (2,946 to 8,625) | 68 (60 to 100) | 10 of 10 |
| quick-reference | 35e5700 | 24,535 (22,764 to 30,406) | -26% | 6 (6 to 7) | 5,407 (4,696 to 9,641) | 2,299 (2,119 to 2,413) | 61 (58 to 64) | 10 of 10 |

### killed, model smaller

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 34,404 (28,131 to 40,218) |  | 6 (4 to 8) | 7,482 (6,364 to 10,003) | 3,988 (3,201 to 4,630) | 66 (59 to 84) | 10 of 10 |
| quick-reference | 35e5700 | 24,616 (20,902 to 30,151) | -28% | 6 (6 to 8) | 4,632 (3,348 to 7,284) | 2,531 (2,195 to 3,033) | 59 (55 to 70) | 10 of 10 |

### service, model larger

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 12,358 (10,484 to 19,314) |  | 3 (3 to 4) | 2,562 (2,035 to 3,465) | 1,426 (1,204 to 2,439) | 22 (18 to 26) | 10 of 10 |
| quick-reference | 35e5700 | 9,698 (9,238 to 12,300) | -22% | 3 (3 to 4) | 2,118 (1,700 to 2,624) | 990 (895 to 1,239) | 20 (17 to 23) | 10 of 10 |

### service, model smaller

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 13,487 (11,576 to 32,779) |  | 4 (3 to 6) | 3,018 (2,601 to 6,175) | 1,366 (1,147 to 4,020) | 15 (12 to 272) | 10 of 10 |
| quick-reference | 35e5700 | 13,371 (12,945 to 14,534) | -1% | 4 (4 to 4) | 2,862 (2,776 to 3,437) | 1,282 (1,186 to 1,379) | 18 (16 to 20) | 10 of 10 |

### matrix, model larger

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 8,205 (6,723 to 9,186) |  | 2 (2 to 3) | 1,722 (1,534 to 1,961) | 953 (723 to 1,094) | 48 (44 to 51) | 10 of 10 |
| quick-reference | 35e5700 | 10,396 (8,132 to 16,092) | +27% | 3 (2 to 3) | 2,550 (1,948 to 3,709) | 924 (816 to 1,827) | 50 (46 to 101) | 10 of 10 |

### matrix, model smaller

| Instructions | Diavlos | Cost | Compared with tmux | Requests | Context added | Output | Seconds | Correct |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| tmux | - | 9,964 (8,780 to 14,037) |  | 3 (3 to 3) | 1,979 (1,822 to 3,146) | 1,122 (905 to 1,597) | 48 (44 to 52) | 10 of 10 |
| quick-reference | 35e5700 | 10,474 (9,561 to 12,750) | +5% | 3 (3 to 4) | 2,337 (1,983 to 3,088) | 1,010 (933 to 1,269) | 49 (45 to 51) | 10 of 10 |
