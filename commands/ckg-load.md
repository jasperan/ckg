---
description: Store this project's graph in Oracle AI Database
argument-hint: "[--domain NAME]"
---

Needs `CKG_ORACLE_DSN`, `CKG_ORACLE_USER` and `CKG_ORACLE_PASSWORD` in the
environment. Run:

```bash
ckg load . $ARGUMENTS && ckg oracle-status
```

If Oracle is not configured, show the user which variables to set, for example
`CKG_ORACLE_DSN=localhost:1521/FREEPDB1`.
