# Issue tracker: GitHub

Issues and PRDs for this repository live as GitHub issues. Use the `gh` CLI for
all operations and infer `gilad-rubin/hypernote` from the repository remote.

## Conventions

- Create an issue with `gh issue create --title "..." --body-file PATH`.
- Read an issue with `gh issue view NUMBER --comments`.
- List issues with `gh issue list`, adding state and label filters as needed.
- Comment with `gh issue comment NUMBER --body "..."`.
- Apply or remove labels with `gh issue edit NUMBER --add-label "..."` or
  `--remove-label "..."`.
- Close with `gh issue close NUMBER --comment "..."`.

## Pull requests as a triage surface

External pull requests are not a request surface. Pull requests remain review
and delivery artifacts; `/triage` should process GitHub issues only.

## Skill routing

- When a skill says "publish to the issue tracker", create a GitHub issue.
- When a skill says "fetch the relevant ticket", use `gh issue view` with its
  comments and labels.
