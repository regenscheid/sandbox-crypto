---
name: computation
description: Computing in the persistent Python and Sage kernels, with the shell for commands and background jobs for long runs, and keeping results as files that can be cited. Use it for exploration, experiments, scripts, long runs, and any number that will be reported or recorded.
---

# Computing in the sandbox

All research code runs in the project's sandbox, through the tools.

## The tools

- `python` runs code in the session's persistent Python kernel, and `sage` in its Sage kernel, where Sage syntax applies: ^ is a power and 1/3 is an exact rational. Variables, imports and loaded data persist between calls. They are the default for computation, analysis and exploration. Each is offered when the environment has the language.
- `shell` runs a bash script in the session workspace, for commands: builds, installs, file operations, and running existing scripts and command-line tools. Each call starts afresh: only files carry over, and stdin is empty.
- `start_job` runs a long shell computation in the background (below).
- `read_file`, `write_file` and `list_files` work on the session workspace, or on shared/... for the project's shared area. To change part of a file, use `edit_file` rather than writing it whole. To search files, use `grep` (a regular expression, by file, count or line) and `glob` (path patterns, with a double star for any depth), whose output is bounded, rather than grep or find in the shell.
- `restart_kernel` starts a kernel afresh, discarding its state.

## Explore in a kernel

Work out a computation step by step in kernel cells. Load the data, build the ring, the lattice basis or the system of equations once, then inspect, test and refine it in later cells, without rebuilding it or writing a script each time. A python -c command or a throwaway script through `shell` starts from nothing on every call, so it repeats the imports and the setup and keeps no intermediate value to look at.

1. Set up in one cell: imports, parameters, the seed, and the objects the work is about. Before the first real use of a library in a session, check in one cell its version and that the functions and methods you will call exist, and put any quirk you find in the briefs you write.
2. Check them in the next cells on a small case with a known answer, then explore: vary parameters, look at intermediate values, and keep what works.
3. When a value took long to compute, save it to a file before going on: pickle, NumPy's save, or Sage's save() and load(). A later cell, run or session can then load it instead of computing it again.
4. When the method is settled and the full run takes many minutes, write it as a script and run it as a background job (Long runs, below).

Use `shell` for what is a command rather than a computation: building a reference implementation, running its tests or an existing tool, or moving files. Install software with `provision` (the environment-setup skill).

A kernel loses its state when it restarts, crashes or runs out of memory, or when an idle environment is suspended; the next cell reports the lost state. Files survive all of these, which is why step 3 saves expensive state: reload it from its file rather than rely on the kernel still holding it.

## Scripts of several steps

A script's exit code is its last command's, so a failed step can hide behind a later one that succeeds. Begin a script of several steps with this line, or check each step:

```sh
set -euo pipefail
```

Under pipefail, a pipe into head can end with status 141, which only means head stopped reading. Before saying a script made its files, check that they exist.

## Write results to files

Print the few aggregates a decision needs, and write the rest to files: JSON for structured results, text for logs and tables. Name the inputs, parameters and seed in the file, so the result can be traced and run again. Record the SHA-256 of the code with each measurement, at the moment it runs, not once for the whole file: a script resumed after an edit keeps the old hash on the results it reuses, or runs them again. When a result file is wrong, fix the code and regenerate the file; never edit it by hand.

Keep the list of requested cases (parameter sets, rows of a table) in one small file that the scripts read. Reports and checks take their rows and counts from that list and from the results, never from numbers written into code, and a cross-check compares the results with the list, so that a missing row still fails. A cross-check follows the standing rule in your system message: its raw outputs are the job logs and per-cell result records, it compares each number it rebuilds from them with the source and with the report, and it hard-codes no value it expects.

```python
import json, pathlib

pathlib.Path("results").mkdir(exist_ok=True)
with open("results/collisions.json", "w") as out:
    json.dump({"bits": bits, "trials": trials, "found": found, "seed": seed}, out, indent=1)
```

In Sage, convert Sage Integers with int() before json.dumps, and write very large values as strings.

Known quirks of this platform's Sage image, as last observed; check one before relying on it:

```text
python script.py           runs a Sage script that does from sage.all import *;
                           sage -python is not a command here
F.from_integer(i)          a finite field's element from an integer; fetch_int is gone
random.Random(int(seed))   random.Random takes an integer seed, not a Sage Integer
```

Where a result claims exactness, compute exactly: integers, rationals and finite-field elements, not floats. A floating-point or sampled estimate is a numerical experiment, and its precision or model belongs beside the value.

When a source's count or bound rests on an assumption about the instance, such as a key that is not degenerate, a system in general position or a matrix of full rank, test it on each instance you measure and record the test beside the result: a match on an instance that breaks the assumption shows nothing about the source. One instance proves little: where a claim is about every key, seed or instance of a kind, measure more than one and say how many; where one must do, say so beside the result. A sampler that leaves out a kind of instance, such as degenerate keys, comes under the standing rule on samples: report the quantity measured with that kind and without it.

## Long output is a sample

Output too long for a tool's result comes back as its head and tail, marked as a sample, and is saved whole to a file the result names. Take no counts, identifiers, rows, or claims about all or none of it from the sample: read the saved file in parts, or compute from it. When the worker itself kept only the start and end of a very large stream, the saved file is a sample too; output that large belongs in a file the script writes.

## Publish, and recorded files

`publish` makes a workspace file an immutable project artifact with its SHA-256, marked as a result. Besides that, the files your calls write are recorded as artifact revisions, unless the project records results only. Either way, `find_artifacts` gives the artifact ID, revision and SHA-256 that pin a file as ledger evidence, in this run or a later one. Publish what you will cite: a result file, a plot, the script that produced them. The recording-results skill shows how to pin them.

## Long runs

Before a long or large run, check the method on a small representative case against known answers, and note its time and memory, unless current pilot evidence already applies. Trivial work needs no pilot. A limit of memory or size past which you skip a computation is derived before running, from the envelope the user stated or the sandbox reports, and recorded with the result. A cell past that limit is not out of reach while some method fits it, as the standing rule on limits in your system message says. Estimate each method's time and memory from a pilot of that method at a smaller size, and its memory from how the library actually stores the objects, not from a byte per entry; run it under the limit and measure where it fails rather than estimate the failure from a bound on one construction. Methods that often fit are a sparse, packed or out-of-core representation, fewer rows than the whole system, reusing the work of a lower degree or a smaller instance, and a smaller instance that settles the same question. Stop only when no method fits the user's limits or the user says so, and then report what each method would need. Record what you tried and what stopped each attempt, and report a cell you did not try as not attempted, which is different from attempted and failed. Never exceed a limit the user set. Then run the full computation as a background job:

- `start_job` takes a script (or argv), its purpose and the progress to expect, and returns a job ID. Jobs keep running after the turn ends.
- `job_status` shows a job's state, its CPU and memory use, and the head and tail of its output. Read its full logs with `read_file`, at the stdout and stderr paths it names.
- `wait_jobs` keeps the turn open, without calling the model, until the jobs end, the watcher needs attention, an agent message reaches you or a delegated run you started ends, and, in a main run, until the user writes.
- `list_jobs` lists the session's jobs, and `cancel_job` stops one, keeping its logs.

A long computation writes its progress to files as it goes, after each cell, parameter set or batch: the results so far and what is done. On start it reads them and skips what is done. Inside one computation of hours, such as a rank or a reduction, keep a checkpoint of its own where the method allows, or choose a method that has one. Size its timeout_seconds from a pilot's time with a margin of one and a half to two times, since a job that times out is not started again. Start a long job with restart: true only when its command is safe to run again and resumes from its checkpoints: the platform then starts a lost job again, up to three times, as further attempts of the same job, and SANDBOX_JOB_ATTEMPT gives the attempt's number. When `wait_jobs` wakes with reason job_lost, read the job's attempts and wait again rather than start the job anew.

Run independent cells (parameter sets, seeds, rows of a table) side by side, as several processes or jobs, when the cores allow, keeping their memory together within the limit the user stated, or the sandbox's where they stated none: one cell at a time on one core leaves the rest of the machine idle.

A kernel cell is for interactive work. A computation of many minutes belongs in a job, where it survives the turn. A job's files are recorded when its completion notice arrives.

## The shared area

Code starts in the session workspace, so a relative shared/ path there is a folder of the session's own. A delegated agent's code starts in its write area instead, `$RUN_WORK`, and can write only there and in `$TMPDIR`; the session's files are at `$SESSION_WORKSPACE`, and shared/ is written with `write_file` (its brief says so). The project's shared area, shared/... in the file and PDF tools, is `$PROJECT_SHARED` in code. Other sessions of the project see files placed there once your call ends, in every environment. Files over 32 MiB are not copied between environments, so publish large results instead. When two sessions change the same file, the later version is kept beside it as a conflict copy, and the call's notices say so.
