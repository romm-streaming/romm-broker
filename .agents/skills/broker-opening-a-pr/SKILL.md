---
name: broker-opening-a-pr
description: The flow from a finished change to an open pull request on romm-broker. Use when about to commit, push or open a PR, when writing a PR description, or when a CI check fails. Covers self-review, the four gates, docs, conventional and signed commits, the AI assistance disclosure, the PR template and where the user signs off. Run by name, it may make its local commits without asking again and still stops before the push and the pull request.
---

One flow, two ways in. Either way the push and the pull request wait for
the user.

## Read first

- `CONTRIBUTING.md` # Workflow
- `CONTRIBUTING.md` # Before you open a PR
- `CONTRIBUTING.md` # AI assistance
- `CONTRIBUTING.md` # Documentation
- `.github/PULL_REQUEST_TEMPLATE.md`
- `.github/workflows/ci.yml` job ci -- the four gates
- `.github/workflows/ci.yml` job image-changes -- the paths that build the image
- `.github/workflows/commit-subjects.yml` job conventional
- `.github/workflows/pr-description.yml` job disclosure
- `docs/content/docs/releases.mdx` -- what a commit type does to the next release

## Steps

Loaded because the description matched what you were about to do: follow
the eight steps, with both stops. Run by the user by name (a slash command,
or the user naming this skill): follow "Run by name". A load by description
match is never a run by name.

1. **Review your own diff** with `broker-reviewing-a-change`. Fix what it
   finds, or list it for the user.
2. **Run the gates** from the command block in `AGENTS.md`. A failure is
   fixed, not worked around.
3. **Docs.** If the change owes a page, write it now with
   `broker-updating-the-docs`.
4. **Prepare the commits** as "Workflow" asks, with a type chosen from what
   `releases.mdx` says it does. Check what your tool adds to a message
   against "AI assistance".
5. **Stop.** Show the diff summary, the gate results and the proposed
   subjects. Commit only on the user's sign-off.
6. **Write the description** from the template, every section filled.
   Draft the "AI assistance" answer from what you really did in this
   session. The user confirms or corrects it: they are the one stating it.
7. **Stop.** The user approves the title, the description and the push.
   Then push and open the pull request, or hand both back.
8. **After a red check**, read the failing job's log, fix the cause, and
   go back to step 2.

### Run by name

The invocation is the user's sign-off for the local commits this flow makes
on the current branch. It is not a sign-off to push, to open the pull
request, to post anything, to commit on `master`, or to amend, rebase or
drop a commit that already exists.

1. **Check the ground.** The branch is not `master`. Commit uncommitted
   work first, as "Workflow" asks, so every pass starts from a commit.
2. **Three passes**, each ending in at most one commit; a pass with
   nothing to change makes none.
   - review: `broker-reviewing-a-change`, fixing what it finds
   - docs: `broker-updating-the-docs`
   - prose: `broker-house-rules`, over the comments, docstrings and log
     strings the diff touches
3. **With subagents in separate worktrees**, run the three at once from
   the same commit and bring their commits over in that order with
   `git cherry-pick -S`. One that does not apply is dropped and that pass
   run again on top. **In any other tool**, run them one after another
   here, committing as each finishes.
4. **Run the gates once.** A failure gets a commit of its own, then the
   gates again.
5. **Summarise**: each commit (hash and subject), the gate results, any
   finding left unfixed.
6. **Continue at step 6 above.**

Subjects say what the commit changes, never which pass made it. If a
signed commit needs a prompt a subagent cannot answer, or fails for any
reason, go back to the eight steps and their stops.

## Done when

- The gates pass on the final tree.
- `git log --format='%h %G? %s' origin/master..` shows every commit
  signed.
- Every section of the description is filled.
- The user has approved the push and the pull request.

## Stop and ask

- Before the first commit, unless the user asked for it or ran this
  skill by name.
- Before the push, and before opening the pull request.
- Before any comment or reply.
- A gate fails twice for the same reason.
- A cherry-pick does not apply after one retry.
- You are on `master`.
