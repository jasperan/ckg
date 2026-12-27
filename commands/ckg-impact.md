---
description: What a change affects, and which tests to run
argument-hint: "[files | --since REV | --symbol NAME]"
---

Run:

```bash
ckg impact $ARGUMENTS
```

Without arguments it reads the uncommitted changes. Then:

1. Fix what is listed under "Broken": it still uses something the change removed.
2. Check each place under "Used by" still works with the change.
3. Consider the files under "Often changed together": is one of them missing from
   this change?
4. Run the listed tests and report the result.
