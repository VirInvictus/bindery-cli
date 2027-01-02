# Using Bindery from a program

Two things help a program use Bindery without guessing: a typed Python module for
reading and checking, and a table of what each command does.

## The Python module

```python
from bindery import api

book = api.Source.of("book.epub")
result = api.audit(book)

if result.status != "done":
    print("not checked:", result.reason)
elif result.clean is False:
    print("problems:", result.data["verdicts"])
elif result.incomplete:
    print("only partly checked:", result.incomplete)
```

| Call | Answers | Judges |
|---|---|---|
| `inspect(source)` | What is in the book | no |
| `capabilities(source)` | What Bindery can safely do to it | no |
| `search(source, query)` | Where a passage is | no |
| `listings(source)` | Code samples and sample files | no |
| `quality(source)` | The `audit quality` grade | no |
| `audit(source, checks)` | The content and archive checks | yes |
| `validate(source, oracle="epubcheck")` | The counts from an installed validator | yes |
| `verify(source, candidate)` | Whether an edit lost content | yes |
| `render(source, candidate)` | Whether the same text looks the same | yes |
| `deltas(before, after)` | What changed between two EPUBCheck reports | no |

**A source is a path and a digest.** `Source.of(path)` takes the file as it is now. If you
already know which bytes you mean, build `Source(path, sha256)` yourself. Each call works
on a private copy with that digest. If the file has changed, the status is `stale`.

**Read `status` first.** A call does not raise for a bad book, a bad argument, or a
missing program.

| Status | Meaning |
|---|---|
| `done` | The call finished |
| `stale` | The file no longer has that digest |
| `refused` | The file or an argument is not accepted |
| `unavailable` | A program it needs is missing or did not start |
| `timeout` | The validator ran out of time |
| `too-large` | The answer is over `max_bytes` |
| `failed` | The book could not be read, or the validator gave no usable report |

**Then read `clean`.** It is `True` only when everything was checked and nothing was found,
`False` when something was found, and `None` when the call does not judge or could not
check everything. `incomplete` lists what is missing.

The module only reads. It has no call that repairs, tags, installs, changes settings, or
saves a report. It prints nothing and uses no network. `to_json()` gives ASCII JSON.

## What each command does

`bindery --help-json` has a `contracts` object with one row for each command:

- `effects`: what it can change, the flags that cause it, and the flags it also `needs`.
  `read_only` is true when it can write only files that you name.
- `exits`: what each exit code can mean, in fixed words. Only `clean` and `valid` say that
  nothing was found. `repair` exits 0 for a partial repair, and `audit` exits 1 for findings.
- `json`: the flag that gives JSON, its main fields, and the field with its version.
- `incomplete_when`: fields that say the answer does not cover everything.
- `runs`: the other programs it may start.
- `prompts`: true only for `review`, where a person decides.
- `limits`: fixed caps.

Names and meanings are only added to, never changed, within one `contract_version` or
`api_version`.
