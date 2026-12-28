# Benchmarks

## published.py: is a second model worth trying?

**This is not a test of agent-hopper.** It runs no model and uses no quota. It reads results that
others published for single models on the same tasks
([SWE-Bench-ProMax V2](https://huggingface.co/datasets/swe-bench-promax/SWE-Bench-ProMax-Trajectories))
and asks how often one model solves what another one missed. Whether a pair that works together
does better than its lead alone can only be shown by running both on the same tasks. What a partner
does for your own work is in `agent-hopper stats`.

```bash
python3 benchmarks/published.py            # Claude Opus 5.6 and GPT-6.3 Astra
python3 benchmarks/published.py --list     # models with published results
```

It needs Python 3.11 or later and a network connection, nothing else.

How to read the result:

- **At least one of a lead and a partner run** assumes that the right run is always picked. It is a
  rough ceiling for two independent tries, not a prediction.
- Compare it with **at least one of two lead runs**: part of the gain comes from trying twice, not
  from the second model.
- The lists at the end show where a pair has the most to win and the most to lose. A test on only
  the first list would flatter the pair: a partner can also spoil what the lead got right.
- **Look at a task before you use it as a test.** The two we opened from the first list for Opus 5.6
  and Astra turned on something the task description never says. In `proxy_pool` the hidden tests
  import `fetcher/sources/ip66.py`; Opus mostly wrote `ip66Fetcher.py`. In `LobsterAI` they pass
  `marketplaceKits` before `installedKits`; Opus chose the other order in all six runs, Astra
  mostly the expected one. Such a task measures who guesses like the original author, so a pair
  that "wins" it proves nothing.
- The 80 tasks are large refactorings, three runs each, made with the publisher's own agent, not
  Claude Code or Codex CLI. Everyday work is easier, and the numbers will differ there.
