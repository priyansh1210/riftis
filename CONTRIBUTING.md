# Working on Riftis

The [README](README.md) explains what Riftis is. This page explains how we work on it: how to choose a task, what a change must fulfil, and how it gets into `main`.

## 1. Set up

You need git, Python 3.15 and [Docker Desktop](https://www.docker.com/products/docker-desktop/). Riftis itself uses only the standard library of Python.

```
git clone https://github.com/priyansh1210/riftis.git
cd riftis
python -m riftis demo
```

Set the name and the address for your commits. They are public, so you may prefer the private address that GitHub offers under Settings > Emails.

```
git config user.name "Your Name"
git config user.email "your-address"
```

Start Docker and run all tests once before you change anything. The first run downloads a Python image.

```
python tests/side_by_side.py
```

It runs the tests in parts, several at the same time, and says at the end how many ran, failed and were skipped. On a computer with 24 threads this takes about 3 minutes. A number behind the command sets how many parts run at once, for example `2` on a small computer. `python -W error -m unittest discover -s tests` runs the same tests one after the other, which takes about 12 minutes.

**All tests run only on Windows at the moment.** On Linux, `test_web`, `test_random_worlds`, `test_proofread` and `test_container` cannot be loaded, `test_isolated` is skipped, and one test in `test_builder` fails. Nobody has tried macOS yet. This is [issue 12](https://github.com/priyansh1210/riftis/issues/12).

## 2. Choose your work from the issues

1. Open the [list of issues](https://github.com/priyansh1210/riftis/issues) and take one that is assigned to nobody. Each says how things are now, what we want, when it is finished and where to start. The label `good first issue` marks the smaller ones, and `ask first` those that need a decision of the owner before any work begins.
2. Write a comment in it: how you want to do it, and whether you would change what "finished" means. For anything that takes more than a day, wait for the answer of the owner.
3. Assign the issue to yourself, or ask the owner to do it. Work on one issue at a time.
4. If you find another problem on the way, open a new issue for it. If you stop, say so in the issue and remove yourself, so that it is free again.

Ask the owner before you

- use anything that costs money or needs a key, such as a cloud model
- let an agent or a script open real websites
- add a dependency
- change how a world is written or how a run is scored
- start a full security audit

## 3. Make the change

Never work on `main`. Make a branch from the newest `main` and name it after the issue:

```
git switch main
git pull
git switch -c 9-linux-container
```

**No shortcuts**

- Everything must work properly before it is called done.
- Do not assume. Run it, read the source or measure it. If you did not check something, say so.
- Fix the cause, not the symptom. Do not hide a failure, weaken a test or write an expected result into the code.
- If something cannot be done properly yet, say so in the issue, and write it under Limitations in the README. Do not leave it quietly in the code.

**Simple code**

- Make the smallest change that solves the whole problem. Leave out options and features that nobody asked for.
- Look first for something in the project or in the standard library that already does it.
- Write like the code around you. A comment says why, not what.
- Small does not mean incomplete: checks of the input, error messages and tests always belong to the change.

**Security**

- Ask who can send something to the code that you change: an agent, a file of a world, or an answer of a language model. Trust none of them.
- Send hostile input to it in a test: far too long, deeply nested, the wrong type, `../` in a path, HTML in a text.
- An agent must never reach the real internet, your files or a key, and must never see the right answer or its score.
- If you find a security hole, tell the owner directly. Do not describe it in a public issue.

**Honest results**

- Never write that a result is new, or that a model was tested, without the evidence for it.
- Give the model, the date, the number of runs and what went wrong, also when the result is disappointing.
- Keep your own results in `runs/`. Git ignores this folder.

## 4. Test it

Write tests that would fail if the behaviour broke. Then prove it: break your code on purpose, see the test fail, and put the code back. If no test notices, the test is not good enough yet.

While you work, run only what you need:

```
python -W error -m unittest discover -s tests -p test_web.py
python -W error -m unittest discover -s tests -p test_web.py -k table
```

Before you push, run all tests:

```
python tests/side_by_side.py
```

If a test fails that has nothing to do with your change, do not skip it. Run it again alone, and report it in the pull request or in a new issue.

## 5. Commit

- One commit holds one thing that belongs together, with its tests.
- Say in one plain sentence what is different now, beginning with a verb. If the reason is not obvious, add it below an empty line.
- Commit under your own name, and only yours.
- **Name no AI tool and no company behind one.** This holds for commit messages, branch names, pull requests, comments, code and documents. Lines such as `Co-Authored-By` or `Generated with` are not allowed either. The only exception, in code and documents but never in a commit message, is a fact about Riftis itself: a model that a study has tested, or a service that Riftis connects to.
- Never commit keys, passwords, personal details, results from `runs/`, or private documents of the project.

Look at what you are about to commit, and add files by name instead of all at once:

```
git status
git add riftis/web.py tests/test_web.py
git diff --cached
git commit -m "Refuse a table whose lines have different numbers of cells"
```

Some programs add their own lines to a commit message. Read all of yours before you push, and correct the newest one with `git commit --amend`:

```
git log origin/main.. --format="%an <%ae>%n%B"
```

## 6. Open a pull request

```
git push -u origin 9-linux-container
```

Test what you pushed in a new folder. This finds files that you forgot to commit:

```
git clone --branch 9-linux-container https://github.com/priyansh1210/riftis.git ../riftis-check
cd ../riftis-check
python tests/side_by_side.py
```

Then open a pull request to `main` with this text:

```
Closes #9

What is different now:

How I checked it (tests, and what I broke on purpose):

What I did not check, and what does not work yet:
```

The owner reads and merges it. Answer comments with new commits on the same branch, and do not rewrite commits that somebody has already read. If `main` has moved on, merge it into your branch and run all tests again.

## Where things are

| Folder | What it holds |
|---|---|
| `riftis/` | The program |
| `tests/` | One file of tests for each part |
| `packs/` | Finished worlds |
| `examples/` | Example agents |
| `experiments/` | Studies, each with its method, results and limits |
| `docs/` | The [full guide](docs/guide.md): the commands, how a world is written, and the known limits |
